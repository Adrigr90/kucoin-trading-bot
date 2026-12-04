"""The read-only queries of E5 (02 §13.2, point 2) against the schema of the CI: each one runs in
a READ ONLY transaction, as tools/e5/extraer.sh runs it, and gives its header. A query that
names a column the schema no longer has fails here, not on the server."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
QUERIES = ROOT / "tools" / "e5"
DAY = "2026-11-07"  # one of the fixed days of the tests, with its partitions

HEADERS = {
    "archivo_dia": "day,tabla,filas,bytes,generation_id",
    "bytes_particiones": "tabla,particion,bytes,filas_estimadas",
    "calidad_minutos": (
        "market,channel,flow_state,minutos,mensajes,mensajes_min,mensajes_max,anomalias,"
        "saltos,reconexiones"
    ),
    "estados_minuto": "status,candle_state,flow_state,minutos",
    "filas_instrumento": "tabla,market,symbol,depth,filas",
    "libros_secuencias": "market,depth,tras_desconexion,pares,iguales,suben,bajan",
    "libros_tiempos": (
        "market,depth,libros,con_m,m_despues_de_p,pm_min,pm_p50,pm_p99,pm_p999,pm_max,rp_min,"
        "rp_p50,rp_p99,rp_p999,rp_max"
    ),
    "mark_mensajes": "market,symbol,flow_state,mensajes,minutos",
    "universo": "market,evaluated_at,en_universo,candidatos_l50",
    "velas_latencia": "market,evidence,state,velas,s_min,s_p50,s_p99,s_max",
    "volumen_pares": (
        "market,symbol,open_time,state,evidence,volume,ws_volume,turnover,ws_turnover"
    ),
}


def test_every_query_has_its_expected_header() -> None:
    assert sorted(p.stem for p in QUERIES.glob("*.sql")) == sorted(HEADERS)


@pytest.mark.parametrize("name", sorted(HEADERS))
def test_the_query_runs_read_only_on_the_schema(
    connect: Callable[..., psycopg.Connection], name: str
) -> None:
    text = (QUERIES / f"{name}.sql").read_text(encoding="utf-8")
    assert "TO STDOUT" in text and ":'dia'" in text
    statement = (
        "\n".join(
            line
            for line in text.replace(":'dia'", f"'{DAY}'").splitlines()
            if not line.startswith("--")
        )
        .rstrip()
        .rstrip(";")
    )
    with connect("postgres", autocommit=False) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        with conn.cursor() as cursor, cursor.copy(statement) as copy:
            output = b"".join(bytes(block) for block in copy)
        conn.rollback()
    assert output.decode("utf-8").splitlines()[0] == HEADERS[name]


def test_the_queries_never_write() -> None:
    for path in QUERIES.glob("*.sql"):
        text = path.read_text(encoding="utf-8").upper()
        for verb in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE ", "ALTER ", "DROP ", "CREATE "):
            assert verb not in text, (path.name, verb)
    script = (QUERIES / "extraer.sh").read_text(encoding="utf-8")
    assert "default_transaction_read_only=on" in script and "statement_timeout=600s" in script
    assert "sudo -u postgres" in script and "quiet_time" in script


def _statement(name: str, day: str) -> str:
    text = (QUERIES / f"{name}.sql").read_text(encoding="utf-8")
    lines = [
        line
        for line in text.replace(":'dia'", f"'{day}'").splitlines()
        if not line.startswith("--")
    ]
    return "\n".join(lines).rstrip().rstrip(";")


def test_the_sequence_is_compared_across_cuts_and_midnight(
    connect: Callable[..., psycopg.Connection], free_day: Callable[[], datetime]
) -> None:
    """E5-09: each known sequence against the previous known one, skipping the intervals
    without a book, with the cut between them said, and the pair across midnight counted on
    its day: 50 (the day before) -> 100, then a cut -> 1, then nothing received -> 2 -> 2."""
    day = free_day()
    slots = [
        (day - timedelta(seconds=10), "valida", 50),
        (day, "valida", 100),
        (day + timedelta(seconds=10), "desconectado", None),
        (day + timedelta(seconds=20), "desconectado", None),
        (day + timedelta(seconds=30), "valida", 1),
        (day + timedelta(seconds=40), "no_recibida", None),
        (day + timedelta(seconds=50), "valida", 2),
        (day + timedelta(seconds=60), "valida", 2),
    ]
    with connect("postgres", autocommit=False) as conn:
        for start, state, sequence in slots:
            conn.execute(
                "INSERT INTO market.depth_slot_status (market, symbol, depth, slot_start, state,"
                " sequence, snapshot_age_ms) VALUES ('SPOT', 'E5SEQ-USDT', 5, %s, %s, %s, %s)",
                (start, state, sequence, None if sequence is None else 100),
            )
        with (
            conn.cursor() as cursor,
            cursor.copy(_statement("libros_secuencias", day.date().isoformat())) as copy,
        ):
            output = b"".join(bytes(block) for block in copy).decode("utf-8")
        conn.rollback()
    assert output.splitlines() == [
        HEADERS["libros_secuencias"],
        "SPOT,5,f,3,1,2,0",
        "SPOT,5,t,1,0,0,1",
    ]
