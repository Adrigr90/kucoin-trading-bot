"""The analysis of E5 (02 §13.2) with synthetic extractions: no server, no database."""

from __future__ import annotations

import json
import math
from pathlib import Path

from tools import medir_e5


def _write(folder: Path, name: str, day: str, header: str, *rows: str) -> None:
    (folder / name).mkdir(parents=True, exist_ok=True)
    (folder / name / f"{day}.csv").write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")


def test_the_tranches_take_the_quantile_and_test_the_sign() -> None:
    # Calibration: REST equal to the WebSocket candle but for a small symmetric noise.
    noise = [0.0, 0.01, -0.01, 0.02, -0.02] * 20
    cal = [("2026-11-18", 10 + i + n, 10 + i) for i, n in enumerate(noise)]
    val = [("2026-11-30", 10 + i, 10 + i) for i in range(100)]
    tranches, zeros = medir_e5.tolerances(cal + val, {"2026-11-18"})
    assert zeros == {}
    assert len(tranches) == 4
    assert all(t.sesgo_ok for t in tranches)
    assert all(t.tolerancia <= 0.02 + 1e-9 for t in tranches)
    # The validation equals exactly: full coverage; a WebSocket 20 % lower is not consistent.
    assert all(t.cobertura == 1.0 for t in tranches if t.n_validacion)
    assert all(t.sensibilidad[0.20] == 0.0 for t in tranches if t.n_validacion)


def test_a_systematic_loss_fails_the_sign_test() -> None:
    """The WebSocket always 1 below REST: the interval of the mean does not contain 0."""
    cal = [("2026-11-18", 100.0 + i + 1, 100.0 + i) for i in range(80)]
    tranches, _ = medir_e5.tolerances(cal, {"2026-11-18"})
    assert tranches and not any(t.sesgo_ok for t in tranches)
    assert all(math.isclose(t.sesgo_medio, 1.0) for t in tranches)


def test_zeros_follow_h17_and_are_counted_apart() -> None:
    pairs = [("d", 0.0, 0.0), ("d", 0.0, 5.0), ("d", 5.0, 0.0), ("d", math.nan, 1.0)]
    tranches, zeros = medir_e5.tolerances(pairs, {"d"})
    assert tranches == [] and zeros == {"ambos_cero": 1, "uno_cero": 2}


def test_the_days_split_two_thirds_to_calibrate() -> None:
    days = [f"2026-11-{d:02d}" for d in range(18, 30)]
    calibration, validation = medir_e5.split_days(days + days)
    assert len(calibration) == 8 and len(validation) == 4
    assert max(calibration) < min(validation)


def test_the_states_follow_the_table_of_3_5() -> None:
    allowed = [
        ("datos", "cerrada_cruzada", "S1"),
        ("datos", "cerrada_rest", "S2"),
        ("datos", "discrepante", "S1"),
        ("sin_operaciones_probable", "ausencia_sin_trades_probable", "S1"),
        ("hueco", "ausencia_no_verificable", "S3"),
        ("sin_explicar", "pendiente_estabilizacion", "S1"),
    ]
    refused = [
        ("datos", "discrepante", "S2"),
        ("sin_operaciones_probable", "ausencia_sin_trades_probable", "S2"),
        ("hueco", "ausencia_no_verificable", "S1"),
        ("datos", "abierta", "S1"),
    ]
    assert all(medir_e5.state_allowed(*k) for k in allowed)
    assert not any(medir_e5.state_allowed(*k) for k in refused)
    rows = [
        {"status": s, "candle_state": c, "flow_state": f, "minutos": "7"} for s, c, f in refused[:1]
    ] + [{"status": "datos", "candle_state": "cerrada_cruzada", "flow_state": "S1", "minutos": "3"}]
    assert medir_e5.states(rows) == (10, [("datos", "discrepante", "S2", 7)])


def test_sessions_from_the_journal() -> None:
    def event(name: str, time: str, **extra: object) -> str:
        return json.dumps({"trade_type": "SPOT", "event": name, "timestamp": time, **extra})

    lines = [
        event("ws_connected", "2026-12-02T00:00:00Z"),
        event(
            "ws_disconnected",
            "2026-12-02T23:30:05Z",
            detail="SessionRotation: planned reconnection after 84600 s",
            down_since="2026-12-02T23:30:00+00:00",
        ),
        event("ws_disconnected", "2026-12-02T23:30:30Z", detail="ProtocolViolation: no ack"),
        event("ws_connected", "2026-12-02T23:31:00Z"),
        event("ws_disconnected", "2026-12-03T01:31:00Z", detail="PongTimeout: 10 s"),
        "not json",
    ]
    found = medir_e5.sessions(lines)["SPOT"]
    assert found.duraciones_s == [84600.0, 7200.0]
    assert dict(found.finales) == {"SessionRotation": 1, "PongTimeout": 1}
    assert found.intentos_fallidos == 1


def test_the_report_puts_everything_together(tmp_path: Path) -> None:
    day = "2026-12-02"
    _write(
        tmp_path,
        "calidad_minutos",
        day,
        "market,channel,flow_state,minutos,mensajes,mensajes_min,mensajes_max,anomalias,saltos,reconexiones",
        "FUTURES,mark-price,S1,100,6000,60,60,0,0,0",
    )
    _write(
        tmp_path,
        "libros_tiempos",
        day,
        "market,depth,libros,con_m,m_despues_de_p,pm_min,pm_p50,pm_p99,pm_p999,pm_max,rp_min,rp_p50,rp_p99,rp_p999,rp_max",
        "SPOT,5,10,10,0,1,12,297,617,960,113,114,129,140,181",
    )
    _write(
        tmp_path,
        "libros_secuencias",
        day,
        "market,depth,tras_desconexion,pares,iguales,suben,bajan",
        "SPOT,5,f,9,0,9,0",
    )
    _write(
        tmp_path, "mark_mensajes", day, "market,flow_state,mensajes,minutos", "FUTURES,S1,60,100"
    )
    _write(
        tmp_path,
        "estados_minuto",
        day,
        "status,candle_state,flow_state,minutos",
        "datos,cerrada_cruzada,S1,100",
    )
    _write(
        tmp_path,
        "velas_latencia",
        day,
        "market,evidence,state,velas,s_min,s_p50,s_p99,s_max",
        "SPOT,vela_cruzada_consistente,cerrada_cruzada,100,15,21,26,38",
    )
    # Three days of pairs: two calibrate and one validates.
    for pairs_day in ("2026-12-01", day, "2026-12-03"):
        _write(
            tmp_path,
            "volumen_pares",
            pairs_day,
            "market,symbol,open_time,state,evidence,volume,ws_volume,turnover,ws_turnover",
            *[
                f"SPOT,BTC-USDT,t{i},cerrada_cruzada,vela_cruzada_consistente,"
                f"{i + 1},{i + 1},{i + 2},{i + 2}"
                for i in range(20)
            ],
        )
    _write(
        tmp_path,
        "bytes_particiones",
        day,
        "tabla,particion,bytes,filas_estimadas",
        "candles,candles_p20261202,1000000,10",
    )
    _write(
        tmp_path,
        "archivo_dia",
        day,
        "day,tabla,filas,bytes,generation_id",
        f"{day},candles,10,500000,g",
    )
    text = "\n".join(medir_e5.report(tmp_path))
    assert "Días: 1, del 2026-12-02 al 2026-12-02." in text
    assert "| SPOT | 5 | 10 | 0 | 12.0 | 297.0 | 960.0 | 114.0 | 129.0 | 140.0 | 181.0 |" in text
    assert "FUTURES: 100 de 100 minutos S1 con 60 mensajes (100.0000%)" in text
    assert "combinaciones fuera de la tabla de 3.5: ninguna" in text
    assert "| SPOT | BTC-USDT | volumen | 1 |" in text
    assert "- PostgreSQL: 1.0 MB al día de media (1 días)" in text
    assert "- Proyección: 0.09 GB con 90 días en PostgreSQL y 0.18 GB de Parquet al año" in text


def test_oracle_memory_is_paired_with_the_server_by_minute() -> None:
    """B30: each consumption sample meets the Oracle value of its minute; without the cache
    is (total - available) / total, with it the page cache is added."""
    reading = {
        "serie_memoria": {
            "desde": "2026-12-04T11:00:00+00:00",
            "paso_s": 60,
            "valores": [35.0, None, 36.0] + [None] * 10,
        }
    }

    def sample(instant: str, available: int, cache: int) -> list[dict[str, str]]:
        return [
            {"instante": instant, "ambito": "maquina", "medida": m, "valor": str(v)}
            for m, v in (
                ("memoria_total", 1000),
                ("memoria_disponible", available),
                ("memoria_cache", cache),
            )
        ]

    samples = (
        sample("2026-12-04T11:00:00+00:00", 650, 400)
        + sample("2026-12-04T11:01:00+00:00", 600, 400)  # Oracle has no value: skipped
        + sample("2026-12-04T11:02:30+00:00", 640, 900)  # with the cache, capped at 100
        + sample("2026-12-04T12:00:00+00:00", 600, 400)  # outside the series: skipped
    )
    assert medir_e5.memory_pairs(reading, samples) == [(35.0, 35.0, 75.0), (36.0, 36.0, 100.0)]
    assert math.isnan(medir_e5.pearson([1.0, 1.0], [2.0, 3.0]))
    assert math.isclose(medir_e5.pearson([1.0, 2.0, 3.0], [2.0, 4.0, 6.0]), 1.0)
