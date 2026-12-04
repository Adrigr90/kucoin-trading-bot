"""The read-only queries of E5 (02 §13.2, point 2) against the schema of the CI: each one runs in
a READ ONLY transaction, as tools/e5/extraer.sh runs it, and gives its header. A query that
names a column the schema no longer has fails here, not on the server."""

from __future__ import annotations

from collections.abc import Callable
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
    "mark_mensajes": "market,flow_state,mensajes,minutos",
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
