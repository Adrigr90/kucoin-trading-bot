"""The analysis of E5 (02 §13.2) with synthetic extractions: no server, no database. Each
finding of the code review (E5-06 to E5-13) has its reproduction here."""

from __future__ import annotations

import json
import math
from decimal import Decimal
from pathlib import Path

import pytest

from tools import medir_e5

D = Decimal


def _cal(pairs: list[tuple[str, str]], day: str = "c") -> list[medir_e5.Pair]:
    return [(day, D(r), D(w)) for r, w in pairs]


def test_exact_decimals_keep_a_tiny_constant_difference() -> None:
    """E5-06: 80 pairs that differ by exactly 1e-17 are a bias, not a zero difference."""
    pairs = _cal([(f"{10 + i}.00000000000000001", f"{10 + i}") for i in range(80)])
    result = medir_e5.tolerances(pairs, {"c"})
    assert result is not None
    assert all(t.cuantil_diagnostico == D("0.00000000000000001") for t in result.tramos)
    assert all(t.estado == "calidad_insuficiente" for t in result.tramos)


def test_a_rejected_bias_has_no_tolerance_and_no_coverage() -> None:
    """E5-07: REST = WS + 1 fails the sign test: no admissible tolerance absorbs the bias,
    and its quantile is only a diagnostic."""
    pairs = _cal([(f"{101 + i}", f"{100 + i}") for i in range(80)])
    pairs += [("v", D(101 + i), D(100 + i)) for i in range(40)]
    result = medir_e5.tolerances(pairs, {"c"})
    assert result is not None and len(result.tramos) == 4
    for t in result.tramos:
        assert t.tolerancia is None and t.estado == "calidad_insuficiente"
        assert t.cuantil_diagnostico == 1 and t.cobertura is None and t.sensibilidad == {}
        assert math.isclose(t.sesgo_medio, 1.0)
    assert result.validacion_evaluable == 0 and result.cobertura_total is None


def test_h17_counts_in_the_validation() -> None:
    """E5-08: with a lowest tolerance of 0, 80 minutes (5, 5) and 80 minutes (5, 0) give a
    coverage of 50 %, not 100 %; both zero is consistent and is counted."""
    pairs = _cal([(f"{1 + i}", f"{1 + i}") for i in range(40)])
    pairs += [("v", D(5), D(5))] * 80 + [("v", D(5), D(0))] * 80 + [("v", D(0), D(0))] * 4
    result = medir_e5.tolerances(pairs, {"c"})
    assert result is not None
    assert result.tramos[0].tolerancia == 0
    zeros = result.ceros
    assert (zeros.ambos_cero_val, zeros.uno_cero_val, zeros.uno_cero_val_dentro) == (4, 80, 0)
    assert result.validacion_evaluable == 164
    assert result.validacion_consistente == 84
    assert math.isclose(result.cobertura_total or 0, 84 / 164)


def test_admissible_tranches_take_the_quantile_and_cover_the_validation() -> None:
    noise = ["0", "0.01", "-0.01", "0.02", "-0.02"] * 20
    pairs = [("c", D(10 + i) + D(n), D(10 + i)) for i, n in enumerate(noise)]
    pairs += [("v", D(10 + i), D(10 + i)) for i in range(100)]
    result = medir_e5.tolerances(pairs, {"c"})
    assert result is not None and len(result.tramos) == 4
    assert all(t.estado == "admisible" and t.tolerancia == D("0.02") for t in result.tramos)
    assert all(t.cobertura == 1.0 for t in result.tramos if t.n_validacion)
    # A WebSocket 20 % lower never passes as consistent.
    assert all(t.sensibilidad[D("0.20")] == 0.0 for t in result.tramos if t.n_validacion)
    assert result.cobertura_total == 1.0


def test_too_few_calibration_minutes_give_nothing() -> None:
    assert medir_e5.tolerances(_cal([("1", "1")] * 7), {"c"}) is None


def test_the_days_split_two_thirds_to_calibrate() -> None:
    days = [f"2026-11-{d:02d}" for d in range(18, 30)]
    calibration, validation = medir_e5.split_days(days + days)
    assert len(calibration) == 8 and len(validation) == 4
    assert max(calibration) < min(validation)


def _event(name: str, time: str, market: str | None = "SPOT", **extra: object) -> str:
    fields: dict[str, object] = {"event": name, "timestamp": time, **extra}
    if market is not None:
        fields["trade_type"] = market
    return json.dumps(fields)


def test_a_stop_of_the_recorder_censors_the_session() -> None:
    """E5-10: a connection stopped after an hour, and a start two days later whose first
    attempt fails, is no session of 48 h: one censored by the stop and one failed attempt."""
    lines = [
        _event("ws_connected", "2026-12-01T00:00:00Z"),
        _event("stop_recorded", "2026-12-01T01:00:00Z", market=None, gaps=0),
        _event("recorder_started", "2026-12-03T01:00:00Z", market=None),
        _event(
            "ws_disconnected", "2026-12-03T01:00:05Z", failed_attempts=1, detail="TimeoutError: x"
        ),
    ]
    found = medir_e5.sessions(lines)["SPOT"]
    assert found.duraciones_s == []
    assert (found.censuradas_por_parada, found.intentos_fallidos) == (1, 1)


def test_whole_sessions_and_those_cut_by_the_window_or_a_restart() -> None:
    lines = [
        # It began before the window: a disconnection with no attempt failed and no session.
        _event("ws_disconnected", "2026-12-01T00:00:05Z", failed_attempts=0, detail="X: y"),
        _event("ws_connected", "2026-12-01T00:01:00Z"),
        _event(
            "ws_disconnected",
            "2026-12-01T23:31:05Z",
            failed_attempts=0,
            detail="SessionRotation: planned reconnection after 84600 s",
            down_since="2026-12-01T23:31:00+00:00",
        ),
        _event("ws_connected", "2026-12-01T23:32:00Z"),
        _event("ws_connected", "2026-12-02T03:00:00Z"),  # an abrupt restart: no stop logged
        "not json",
    ]
    found = medir_e5.sessions(lines)["SPOT"]
    assert found.duraciones_s == [84600.0]
    assert dict(found.finales) == {"SessionRotation": 1}
    assert found.censuradas_por_parada == 1  # the session cut by the restart
    assert found.censuradas_por_ventana == 2  # the first, and the one open at the end


def test_mark_frequency_by_instrument_and_state() -> None:
    """E5-13: 10 S1 minutes with 60 and 90 S2 minutes with 30 are 100 % of S1, 10 % of all."""
    base = {"market": "FUTURES", "symbol": "XBTUSDTM"}
    rows = [
        {**base, "flow_state": "S1", "mensajes": "60", "minutos": "10"},
        {**base, "flow_state": "S2", "mensajes": "30", "minutos": "90"},
    ]
    assert medir_e5.mark_frequency(rows)[("FUTURES", "XBTUSDTM")] == {
        "minutos": 100,
        "con_60": 10,
        "minutos_s1": 10,
        "s1_con_60": 10,
    }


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
        {"status": "datos", "candle_state": "discrepante", "flow_state": "S2", "minutos": "7"},
        {"status": "datos", "candle_state": "cerrada_cruzada", "flow_state": "S1", "minutos": "3"},
    ]
    assert medir_e5.states(rows) == (10, [("datos", "discrepante", "S2", 7)])


def test_oracle_memory_is_paired_with_the_server_by_minute() -> None:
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


HEADERS = {
    "archivo_dia": "day,tabla,filas,bytes,generation_id",
    "bytes_particiones": "tabla,particion,bytes,filas_estimadas",
    "calidad_minutos": "market,channel,flow_state,minutos,mensajes,mensajes_min,mensajes_max,"
    "anomalias,saltos,reconexiones",
    "estados_minuto": "status,candle_state,flow_state,minutos",
    "filas_instrumento": "tabla,market,symbol,depth,filas",
    "libros_secuencias": "market,depth,tras_desconexion,pares,iguales,suben,bajan",
    "libros_tiempos": "market,depth,libros,con_m,m_despues_de_p,pm_min,pm_p50,pm_p99,pm_p999,"
    "pm_max,rp_min,rp_p50,rp_p99,rp_p999,rp_max",
    "mark_mensajes": "market,symbol,flow_state,mensajes,minutos",
    "universo": "market,evaluated_at,en_universo,candidatos_l50",
    "velas_latencia": "market,evidence,state,velas,s_min,s_p50,s_p99,s_max",
    "volumen_pares": "market,symbol,open_time,state,evidence,volume,ws_volume,turnover,ws_turnover",
}


def _extraction(folder: Path, days: list[str]) -> None:
    """A complete extraction whose files hold only their headers, plus a few rows."""
    for name in medir_e5.QUERIES:
        (folder / name).mkdir(parents=True, exist_ok=True)
        for day in days:
            (folder / name / f"{day}.csv").write_text(HEADERS[name] + "\n", encoding="utf-8")
    (folder / medir_e5.JOURNAL).write_text("", encoding="utf-8")


def test_an_incomplete_extraction_is_refused(tmp_path: Path) -> None:
    """E5-11: a missing day is never silently dropped; a folder that does not exist fails;
    a CSV with only its header is a valid day without rows."""
    days = medir_e5.window(medir_e5.date(2026, 11, 18), medir_e5.date(2026, 11, 21))
    assert medir_e5.missing(tmp_path / "nada", days) == [str(tmp_path / "nada")]
    _extraction(tmp_path, days)
    assert medir_e5.missing(tmp_path, days) == []
    (tmp_path / "volumen_pares" / "2026-11-21.csv").unlink()
    assert medir_e5.missing(tmp_path, days) == ["volumen_pares/2026-11-21.csv"]
    assert medir_e5.main([str(tmp_path), "--desde", "2026-11-18", "--hasta", "2026-11-21"]) == 1
    assert (
        medir_e5.main([str(tmp_path / "nada"), "--desde", "2026-11-18", "--hasta", "2026-11-18"])
        == 1
    )


def test_the_report_puts_everything_together(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    days = medir_e5.window(medir_e5.date(2026, 12, 1), medir_e5.date(2026, 12, 3))
    _extraction(tmp_path, days)
    day = "2026-12-02"

    def add(name: str, *rows: str, on: str = day) -> None:
        path = tmp_path / name / f"{on}.csv"
        path.write_text(path.read_text(encoding="utf-8") + "\n".join(rows) + "\n", encoding="utf-8")

    add("calidad_minutos", "FUTURES,mark-price,S1,100,6000,60,60,0,0,0")
    add("libros_tiempos", "SPOT,5,10,10,0,1,12,297,617,960,113,114,129,140,181")
    add("libros_secuencias", "SPOT,5,f,9,0,9,0", "SPOT,5,t,1,0,0,1")
    add("mark_mensajes", "FUTURES,XBTUSDTM,S1,60,100")
    add("estados_minuto", "datos,cerrada_cruzada,S1,100")
    add("velas_latencia", "SPOT,vela_cruzada_consistente,cerrada_cruzada,100,15,21,26,38")
    for pairs_day in days:  # two days calibrate and one validates
        add(
            "volumen_pares",
            *[
                f"SPOT,BTC-USDT,t{i},cerrada_cruzada,vela_cruzada_consistente,"
                f"{i + 1},{i + 1},{i + 2},{i + 2}"
                for i in range(20)
            ],
            on=pairs_day,
        )
    add("bytes_particiones", "candles,candles_p20261202,1000000,10")
    add("archivo_dia", f"{day},candles,10,500000,g")
    output = tmp_path / "salida.md"
    assert (
        medir_e5.main(
            [str(tmp_path), "--desde", days[0], "--hasta", days[-1], "--salida", str(output)]
        )
        == 0
    )
    text = output.read_text(encoding="utf-8")
    assert "Ventana pedida: 3 días, del 2026-12-01 al 2026-12-03; ningún archivo falta." in text
    assert "| SPOT | 5 | 10 | 0 | 12.0 | 297.0 | 960.0 | 114.0 | 129.0 | 140.0 | 181.0 |" in text
    assert "| SPOT | 5 | t | 1 | 0 | 0 | 1 |" in text
    assert "| FUTURES | XBTUSDTM | 100 | 100 | 100 | 100 |" in text
    assert "combinaciones fuera de la tabla de 3.5: ninguna" in text
    assert "| SPOT | BTC-USDT | volumen | 1 | admisible | 0 | 0 |" in text
    assert "- SPOT BTC-USDT volumen: validación evaluable 20, consistente 20 (1.000)" in text
    assert "- PostgreSQL: 0.3 MB al día de media (3 días)" not in text  # only one day has rows
    assert "- Parquet: 0.5 MB al día de media (1 días archivados)" in text
    assert "Sin pares: falta una lectura con la serie al minuto" in text
