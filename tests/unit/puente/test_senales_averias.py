"""The fault model of the signal side of the bridge (02 §7.4.10): signals, rows and terminal
states that arrive late or are confirmed after their recorded_at, evaluations late, lost or
not made (a process down), and liberations known late. Rules P1 to P4 and P8.

Each row has its ``recorded_at`` and the instant it is confirmed, which may be later: a
reading at ``rho_n`` sees what is confirmed by then with ``recorded_at`` at or before the
cut. The oracle of P2 is the walk with everything: a terminal result is the one it gives."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from itertools import pairwise
from unittest import mock

from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.puente import senales as modulo
from kbot.puente.calendario import Calendario
from kbot.puente.recorrido import recorrer
from kbot.puente.senales import (
    EstadoPuente,
    Lado,
    Lectura,
    Referencia,
    SenalLeida,
    Version,
    evaluar,
)
from kbot.puente.velas import EstadoMinuto, Velas, segun, ventana
from kbot.strategies.recorded import CandleRow
from tests.unit.puente.datos import MARKET, SYMBOL, Prueba, at, fila, senal, velas

CAL = Calendario()
INST = (MARKET, SYMBOL)
SEC = timedelta(seconds=1)
DECIDED = {"decidida", "ocupado", "opuestas", "posicion_tomada", "precio_pasado", "sin_referencia"}


class Breakout(Prueba):
    family = "breakout"


FICHAS = {("tendencia", "h", "c"): Prueba(), ("breakout", "h", "c"): Breakout()}


@dataclass(frozen=True)
class Mundo:
    filas: tuple[tuple[CandleRow, datetime], ...]  # each with the instant it is confirmed
    estados: tuple[tuple[EstadoMinuto, datetime], ...]
    senales: tuple[tuple[SenalLeida, datetime], ...]
    evaluaciones: tuple[tuple[datetime, datetime], ...]  # (E_n, rho_n) of those made
    referencia: Referencia | None
    liberacion: timedelta  # after X, when a position is closed
    aviso: timedelta  # after the liberation, when the bridge knows it
    vigencia: timedelta  # how long a signal is looked at


@st.composite
def mundos(draw) -> Mundo:
    filas, estados = [], []
    for m in range(15):
        row_at = draw(st.integers(1, 20))
        state_at = row_at + draw(st.integers(0, 20))
        late = SEC * draw(st.sampled_from([0, 0, 0, 10, 40]))
        if m >= 5 and draw(st.integers(0, 9)) == 0:
            state = EstadoMinuto(at(m), "ausencia_no_verificable", at(m + 1, state_at))
            estados.append((state, state.recorded_at + late))
            continue
        row = fila(m, draw(st.sampled_from(["98", "99", "101", "102"])), row_at)
        filas.append((row, row.recorded_at + late))
        state = EstadoMinuto(at(m), "cerrada_rest", at(m + 1, state_at))
        estados.append((state, state.recorded_at + late))
    senales = []
    for i in range(draw(st.integers(1, 4))):
        family = draw(st.sampled_from(["tendencia", "breakout"]))
        d = draw(st.sampled_from([1, -1]))
        written = at(5, draw(st.integers(0, 240)))
        atr = draw(st.sampled_from([1.0, 3.0]))
        signal = replace(senal(d, family, written), levels=(("atr", atr), ("disparo", 100.0)))
        leida = SenalLeida(f"s{i}", signal, Version(family, "h", "c", f"{family}@1"), written)
        senales.append((leida, written + SEC * draw(st.sampled_from([0, 0, 20]))))
    evaluaciones = []
    e = at(5, 30)
    while e <= at(13):
        if draw(st.integers(0, 9)) > 0:  # else the process was down then
            evaluaciones.append((e, e + SEC * draw(st.sampled_from([0, 1, 3, 6, 9]))))
        e += CAL.cadencia
    price = draw(st.sampled_from([None, "99", "100.5", "103"]))
    return Mundo(
        tuple(filas),
        tuple(estados),
        tuple(senales),
        tuple(evaluaciones),
        Referencia(D(price), at(5), at(5, 1)) if price is not None else None,
        SEC * draw(st.integers(0, 120)),
        SEC * draw(st.integers(0, 60)),
        draw(st.sampled_from([modulo.VIGENCIA, SEC * 90, SEC * 200])),
    )


def _lectura(w: Mundo, e: datetime, rho: datetime, abiertas: dict, reverse: bool) -> Lectura:
    corte = CAL.corte(e)

    def seen(pairs):
        return tuple(x for x, confirmed in pairs if confirmed <= rho and x.recorded_at <= corte)

    known = {
        clave: x + w.liberacion
        for clave, x in abiertas.items()
        if x + w.liberacion + w.aviso <= rho
    }
    signals = tuple(s for s in seen(w.senales) if s.senal.at >= corte - w.vigencia)
    lado = Lado(velas(seen(w.filas), seen(w.estados), corte), w.referencia, known)
    return Lectura(e, rho, tuple(reversed(signals)) if reverse else signals, {INST: lado})


def play(w: Mundo, reverse: bool = False):
    estado, out, abiertas = EstadoPuente(), [], {}
    for e, rho in w.evaluaciones:
        lectura = _lectura(w, e, rho, abiertas, reverse)
        with mock.patch.object(modulo, "VIGENCIA", w.vigencia):
            result = evaluar(estado, lectura, FICHAS, CAL)
        for entrada in result.entradas:
            abiertas[entrada.clave] = entrada_x(result, entrada.intent.signal_id)
        out.append((lectura, result))
        estado = result.estado
    return out


def entrada_x(result, signal_id: str) -> datetime:
    return next(r.d for r in result.resultados if r.signal_id == signal_id)


@settings(max_examples=200, deadline=None)
@given(mundos())
def test_the_signal_side_keeps_its_rules_under_faults(w: Mundo) -> None:
    run = play(w)
    everything = velas([x for x, _ in w.filas], [x for x, _ in w.estados], at(30))
    valid = {r.registro.e for _, r in run if r.registro.valida}
    seen: dict[str, object] = {}
    taken: list[tuple[datetime, datetime]] = []
    for lectura, result in run:
        e = lectura.e
        if not result.registro.valida:
            assert result.resultados == () and result.entradas == (), "P1 | a lost evaluation"
        for r in result.resultados:
            assert r.signal_id not in seen, f"P2 | {r.signal_id} ends twice"
            seen[r.signal_id] = r
            leida = next(s for s, _ in w.senales if s.signal_id == r.signal_id)
            if r.estado == "sin_resolver":
                assert leida.senal.at < CAL.corte(e) - w.vigencia, "P2 | only after its window"
                assert r.d is None and r.decision is None, "P2 | and without a decision"
                continue
            full = recorrer(
                FICHAS[(leida.version.family, "h", "c")],
                leida.senal,
                everything,
            )
            assert full.decision is not None and (full.decision.outcome, full.decision.at) == (
                r.decision.outcome,
                r.d,
            ), f"P2 | {r.signal_id}: never by a future not received"
            if r.estado in DECIDED:
                assert r.juicio == e and CAL.juicio(r.d) == e, f"P1 | {r.estado} judged in E*(X)"
            elif r.estado == "tarde":
                assert CAL.juicio(r.d) < e and CAL.juicio(r.d) in valid, "P1 | tarde"
            elif r.estado == "no_evaluada":
                assert CAL.juicio(r.d) < e and CAL.juicio(r.d) not in valid, "P1 | no_evaluada"
        if result.registro.valida:
            waiting = [s.senal.at for s in result.estado.pendientes.values()]
            assert all(at >= CAL.corte(e) - w.vigencia for at in waiting), (
                "P2 | nobody waits after its window"
            )
        for entrada in result.entradas:
            (r,) = [x for x in result.resultados if x.signal_id == entrada.intent.signal_id]
            assert r.estado == "decidida", "P1 | only a decision judged in time gives an intent"
            taken.append((r.d, r.d + w.liberacion))
    taken.sort()
    for (_, end), (start, _) in pairwise(taken):
        assert start >= end, "P4 | one position per instrument at a time"
    again = play(w, reverse=True)
    assert [r for _, r in again] == [r for _, r in run], "P3 | any order of the signals"
    assert [r for _, r in play(w)] == [r for _, r in run], "P8 | replay gives the same"


def test_replaying_from_the_record_gives_the_same() -> None:
    """The record keeps what was read; a replay with only that gives the same (P8)."""
    rows = [fila(m, "99" if m != 6 else "101") for m in range(10)]
    states = [EstadoMinuto(at(m), "cerrada_rest", at(m + 1, 3)) for m in range(10)]
    leida = SenalLeida("s1", senal(), Version("tendencia", "h", "c", "tendencia@1"), at(5, 20))
    ref = Referencia(D("100.5"), at(7), at(7, 1))
    corte = CAL.corte(at(7, 30))
    visible = Lado(
        velas(
            [r for r in rows if r.recorded_at <= corte],
            [s for s in states if s.recorded_at <= corte],
            corte,
        ),
        ref,
    )
    first = evaluar(
        EstadoPuente(), Lectura(at(7, 30), at(7, 31), (leida,), {INST: visible}), FICHAS, CAL
    )
    seen, gone = first.registro.vistas[INST], first.registro.faltan.get(INST, ())
    empty = Velas(MARKET, SYMBOL, ventana(senal()), ())
    replayed = Lado(segun(empty, seen, gone, rows, states, corte), ref)
    again = evaluar(
        EstadoPuente(), Lectura(at(7, 30), at(7, 31), (leida,), {INST: replayed}), FICHAS, CAL
    )
    assert again == first, "P8 | the record is enough to replay"
