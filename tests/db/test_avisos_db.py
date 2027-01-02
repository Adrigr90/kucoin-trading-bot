"""The notices over PostgreSQL (``02`` §13.3.3, AV12): an alert that is confirmed late is told, and
only once. With the role that looks, and with others writing at the same time.

The rules, as "AVn | what failed", are those of 02 §13.3.8."""

from __future__ import annotations

import itertools
import json
import random
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.avisos import fuentes, textos
from kbot.core.clock import to_rfc3339
from tests.db.objeciones import OBJECT, Connect
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_alimento import ingest as ingest
from tests.db.test_ciclo_db import Mesa
from tests.db.test_objeciones_db import Soltada, rests
from tests.db.test_objeciones_db import solo_las_suyas as solo_las_suyas
from tests.db.test_resultados import check
from tests.db.test_silencios_db import Mundo
from tests.db.test_silencios_db import mundo as mundo

pytestmark = pytest.mark.db

EMIT = """
SELECT ops.emit_event(NULL, NULL, NULL, 'alerta', 'alertas', k, 'x', NULL, '{"motivo":"x"}', false)
FROM unnest(%s::text[]) WITH ORDINALITY AS t (k, n) ORDER BY n
"""


class Antes:
    """A connection of the one that looks, where something happens before its query number ``k``."""

    def __init__(self, conn: psycopg.Connection, k: int, what: Callable[[], Any]) -> None:
        self.conn, self.k, self.what, self.asked = conn, k, what, 0

    def execute(self, *given: Any) -> Any:
        self.asked += 1
        if self.asked == self.k:
            self.what()
        return self.conn.execute(*given)


class Lector:
    """The passes over the base. What one remembers goes to a file, and the next one reads it."""

    def __init__(self, connect: Connect, mark: str) -> None:
        self.connect, self.mark = connect, mark
        with connect("postgres") as conn:
            (self.desde,) = conn.execute("SELECT clock_timestamp()").fetchone()  # type: ignore[misc]
        self.guardado = json.dumps({"desde": to_rfc3339(self.desde)})
        self.contadas: list[str] = []
        self.paginas: list[int] = []

    def pasada(self, k: int = 0, what: Callable[[], Any] = int, corte: bool = False) -> list[str]:
        """What is told. ``corte``: the machine goes off before what was seen is saved."""
        memory = json.loads(self.guardado)
        with closing(fuentes.abre(lambda: self.connect("kbot_watchdog", autocommit=False))) as conn:
            looked = Antes(conn, k, what)
            read = fuentes.lee_alertas(looked, memory, datetime.now(UTC))  # type: ignore[arg-type]
        check("AV12", looked.asked >= k, f"the query {k} was not asked")
        keys = [h.clave.removeprefix("alerta:") for h in fuentes.ve_base(read, (), memory).hechos]
        told = [key for key in keys if self.mark in key]
        if not corte:
            self.guardado = json.dumps(memory)
            self.contadas += told
            self.paginas.append(len(read.alertas))
        return told

    def al_dia(self, more: int = 0) -> None:
        """Until a page is not full, which those of the other tests may fill, and ``more``."""
        self.pasada()
        while self.paginas[-1] == fuentes.DE_UNA:
            self.pasada()
        for _ in range(more):
            self.pasada()

    @property
    def piso(self) -> int:
        return int(json.loads(self.guardado)["piso"])


class Escritor:
    """Somebody that emits alerts in a transaction that lasts as long as it likes."""

    def __init__(self, connect: Connect, mark: str) -> None:
        self.conn, self.mark = connect("postgres", autocommit=False), mark

    def emite(self, *names: str) -> None:
        self.conn.execute(EMIT, ([f"{self.mark}:{name}" for name in names],))

    def acaba(self) -> None:
        self.conn.commit()


@pytest.fixture
def mark() -> str:
    """Of the alerts of this test: the base keeps those of the others."""
    return f"prueba:{uuid.uuid4().hex}"


@pytest.fixture
def lector(connect: Connect, mark: str) -> Lector:
    found = Lector(connect, mark)
    found.al_dia(1)
    return found


@pytest.fixture
def escritores(connect: Connect, mark: str) -> Iterator[Callable[[], Escritor]]:
    made: list[Escritor] = []

    def another() -> Escritor:
        made.append(Escritor(connect, mark))
        return made[-1]

    yield another
    for one in made:
        one.conn.close()


def once(lector: Lector, *names: str) -> None:
    expected = Counter(f"{lector.mark}:{name}" for name in names)
    told = Counter(lector.contadas)
    check("AV12", told == expected, f"missing {expected - told}, repeated {told - expected}")


def test_one_that_is_confirmed_late_is_told_once(lector: Lector, escritores: Any) -> None:
    """The first takes its number before, and ends after the second and after several passes."""
    first, second = escritores(), escritores()
    first.emite("lenta")
    second.emite("rápida")
    second.acaba()
    for _ in range(3):
        lector.pasada()
    once(lector, "rápida")
    below = lector.piso
    second.emite("otra")
    second.acaba()
    lector.pasada()
    first.acaba()
    check("AV12", lector.pasada() == [f"{lector.mark}:lenta"], "the late one is not told")
    for _ in range(3):
        lector.pasada()
    once(lector, "rápida", "otra", "lenta")
    check("AV12", lector.piso > below, "the floor stays for ever")
    check("AV12", json.loads(lector.guardado)["vistas"] == [], "what was seen is kept for ever")


def test_the_archiver_that_lasts_an_hour(
    mundo: Mundo, connect: Connect, lector: Lector, escritores: Any
) -> None:
    """The one that lasts most (§9): what it says of a result has a number from the beginning."""
    life = Soltada(mundo.admin, mundo.symbol, [rests("minuto_vacio", mundo.minute(3))])
    mundo.sign("tarde", mundo.minute(3))
    lector.mark = f"objecion:{life.result}"
    other = escritores()
    with connect("kbot_archive", autocommit=False) as archiver:
        for day in (datetime.now(UTC).date() - timedelta(days=1), datetime.now(UTC).date()):
            archiver.execute(OBJECT, (day,))
        for n in range(4):
            other.emite(f"{n}")
            other.acaba()
            check("AV12", lector.pasada() == [], "it is not confirmed yet")
        archiver.commit()
    for _ in range(4):
        lector.pasada()
    check("AV12", len(lector.contadas) == 1, f"told {len(lector.contadas)} times")


@pytest.mark.parametrize("first_reading", [False, True])
@pytest.mark.parametrize("k", range(1, 6))
def test_it_is_confirmed_between_two_queries_of_a_pass(
    connect: Connect, mark: str, escritores: Any, k: int, first_reading: bool
) -> None:
    """``k``: before which one. The last one is after the pass."""
    lector = Lector(connect, mark)
    if not first_reading:
        lector.al_dia()
    slow, quick = escritores(), escritores()
    slow.emite("lenta")
    quick.emite("antes")
    quick.acaba()
    if not first_reading:
        lector.pasada()
    asked = 5 if first_reading else 4  # the first one looks for its floor too

    def ends() -> None:
        slow.acaba()
        quick.emite("después")
        quick.acaba()

    if k <= asked:
        lector.pasada(k, ends)
    else:
        lector.pasada()
        ends()
    lector.al_dia(3)
    once(lector, "lenta", "antes", "después")


def test_more_than_five_hundred_at_once(lector: Lector, escritores: Any) -> None:
    """A page does not say that there is nothing more: the floor waits for the last one."""
    names = [f"{n:04}" for n in range(1203)]
    slow, quick = escritores(), escritores()
    slow.emite("lenta")
    below = lector.piso
    quick.emite(*names[:700])
    quick.acaba()
    lector.pasada()
    quick.emite(*names[700:])
    quick.acaba()
    check("AV12", lector.piso == below, "the floor went up with alerts still to be read")
    for _ in range(3):
        lector.pasada()
    slow.acaba()
    for _ in range(3):
        lector.pasada()
    once(lector, *names, "lenta")
    check("AV12", max(lector.paginas) == fuentes.DE_UNA, f"{lector.paginas}")
    in_order = [key for key in lector.contadas if not key.endswith("lenta")]
    check("AV12", in_order == sorted(in_order), "not in their order")


def test_a_cut_before_the_floor_is_saved(lector: Lector, escritores: Any) -> None:
    """The pass has not been: the next one tells the same."""
    slow, quick = escritores(), escritores()
    slow.emite("lenta")
    quick.emite("a", "b")
    quick.acaba()
    cut = lector.pasada(corte=True)
    check("AV12", lector.pasada() == cut, "another pass tells something else")
    slow.acaba()
    cut = lector.pasada(corte=True)
    check("AV12", cut == [f"{lector.mark}:lenta"] == lector.pasada(), "the late one, after a cut")
    cut = lector.pasada(corte=True)
    lector.pasada()
    once(lector, "a", "b", "lenta")


def test_what_is_given_back_does_not_hold_the_floor(lector: Lector, escritores: Any) -> None:
    gone, other = escritores(), escritores()
    gone.emite("nunca")
    other.emite("sí")
    other.acaba()
    below = lector.piso
    lector.pasada()
    gone.conn.rollback()
    for _ in range(2):
        lector.pasada()
    once(lector, "sí")
    check("AV12", lector.piso > below, "a transaction that was given back holds the floor")


def test_many_write_at_once(connect: Connect, mark: str) -> None:
    """Without choosing when: eight that write, end or give it back as they like, and one that
    looks all the time."""
    lector, good, errors = Lector(connect, mark), [], []
    until = time.monotonic() + 12

    def writes(who: int) -> None:
        chance = random.Random(who)
        try:
            with connect("postgres", autocommit=False) as conn:
                for n in itertools.count():
                    if time.monotonic() > until:
                        return
                    names = [f"{mark}:{who}-{n}-{k}" for k in range(chance.randint(1, 4))]
                    for name in names:
                        conn.execute(EMIT, ([name],))
                        time.sleep(chance.choice([0, 0, 0.001, 0.02]))
                    if chance.random() < 0.02:
                        time.sleep(1)
                    if chance.random() < 0.2:
                        conn.rollback()
                    else:
                        conn.commit()
                        good.extend(names)
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=writes, args=(who,)) for who in range(8)]
    for thread in threads:
        thread.start()
    while any(thread.is_alive() for thread in threads):
        lector.pasada()
    for thread in threads:
        thread.join()
    check("AV12", not errors, f"{errors}")
    lector.al_dia(2)
    enough = len(good) > 500 and len(lector.paginas) > 15
    check("AV12", enough, f"{len(good)} in {len(lector.paginas)} passes: too few to tell")
    missing, repeated = Counter(good) - Counter(lector.contadas), Counter(lector.contadas)
    check("AV12", not missing, f"{len(missing)} of {len(good)} are not told: {[*missing][:5]}")
    repeated -= Counter(good)
    check("AV12", not repeated, f"told twice, or never confirmed: {[*repeated][:5]}")
    check("AV12", json.loads(lector.guardado)["vistas"] == [], "the floor did not get to the end")


def test_the_number_comes_after_the_lock(
    admin: psycopg.Connection, connect: Connect, escritores: Any
) -> None:
    """What the floor rests on [H]: who has a number is among those that write. One that cannot
    have the lock has not taken a number."""
    last = "SELECT last_value, is_called FROM ops.events_seq_seq"
    writer = escritores()
    with connect("postgres", autocommit=False) as holds:
        holds.execute("LOCK TABLE ops.events IN SHARE MODE")
        before = admin.execute(last).fetchone()
        waits = threading.Thread(target=writer.emite, args=("una",))
        waits.start()
        for _ in range(100):
            waiting = admin.execute(
                "SELECT count(*) FROM pg_locks WHERE relation = 'ops.events'::regclass"
                " AND mode = 'RowExclusiveLock' AND NOT granted"
            ).fetchone()
            if waiting == (1,):
                break
            time.sleep(0.05)
        check("AV12", waiting == (1,), "nobody waits for the lock")
        check("AV12", admin.execute(last).fetchone() == before, "it took a number without it")
        holds.rollback()
    waits.join()
    check("AV12", admin.execute(last).fetchone() != before, "it never took its number")


def test_from_where_it_begins(admin: psycopg.Connection, connect: Connect, mark: str) -> None:
    """The first time, from ten minutes before. With what was told lost, or another base, from a
    day before that."""
    written = {
        "de anteayer": timedelta(days=1, minutes=11), "de ayer": timedelta(days=1, minutes=-5),
        "de hace once minutos": timedelta(minutes=11), "de hace nueve": timedelta(minutes=9),
        "de ahora": timedelta(0),
    }  # fmt: skip
    for name, ago in written.items():
        admin.execute(
            "INSERT INTO ops.events (event_id, kind, consumer, dedupe_key, correlation_id, payload,"
            " payload_sha256, is_risk, recorded_at) VALUES (uuidv7(), 'alerta', 'alertas', %s, 'x',"
            " '{}', %s, false, clock_timestamp() - %s)",
            (f"{mark}:{name}", "0" * 64, ago),
        )
    lector = Lector(connect, mark)
    lector.al_dia()
    once(lector, "de hace nueve", "de ahora")
    for lost in ({}, {"base": "1:2", "piso": 10**12, "vistas": [], "marca": None}):
        lector.guardado, lector.contadas = json.dumps(lost), []
        lector.al_dia(2)
        once(lector, *[name for name in written if name != "de anteayer"])


def test_another_database_is_another_base(connect: Connect) -> None:
    said = []
    for where in ({}, {"dbname": "postgres"}):
        with connect("postgres", **where) as conn:
            (found,) = conn.execute(fuentes.ESTA).fetchone()  # type: ignore[misc]
            said.append(found.split(":"))
    (cluster, here), (same, there) = said
    check("AV12", cluster == same and here != there, f"{said}")


def test_it_only_looks_and_it_does_not_wait_for_ever(connect: Connect) -> None:
    def opens() -> psycopg.Connection:
        return connect("kbot_watchdog", autocommit=False)

    with closing(fuentes.abre(opens)) as conn, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        conn.execute("CREATE TEMP TABLE algo (n int)")
    with connect("postgres", autocommit=False) as holds:
        holds.execute("LOCK TABLE ops.events IN ACCESS EXCLUSIVE MODE")
        begins = time.monotonic()
        with closing(fuentes.abre(opens)) as conn, pytest.raises(psycopg.errors.QueryCanceled):
            fuentes.lee_alertas(conn, {}, datetime.now(UTC))
        check("AV8", time.monotonic() - begins < 8, "the pass waits for who has the table")


def test_the_blocks_are_those_of_the_last_evaluation(
    admin: psycopg.Connection, connect: Connect, tmp_path: Path, feed_partitions: None
) -> None:
    """As svc-risk writes it, and with the role that looks."""

    def blocks(paper: int) -> tuple[str, ...]:
        with closing(fuentes.abre(lambda: connect("kbot_watchdog", autocommit=False))) as conn:
            return fuentes.lee_bloqueos(conn, paper)

    with connect("kbot_risk") as service:
        mesa = Mesa(admin, service, tmp_path)
        check("AV8", blocks(mesa.paper) == (), "an account that nobody has evaluated")
        mesa.evaluated()
        check("AV8", blocks(mesa.paper) == (), f"{blocks(mesa.paper)} in an account that is well")
        mesa.evaluated(latido_watchdog=None, arranque=False)
        found = blocks(mesa.paper)
        check("AV8", "sin_watchdog" in found and len(found) > 1, f"{found}")
    seen = fuentes.ve_base(None, found, {}).malas
    check("AV6", {c.clave for c in seen} == {f"base:{code}" for code in found}, f"{seen}")
    check("AV6", set(found) <= set(textos.BLOQUEOS), f"{found}, without words")
