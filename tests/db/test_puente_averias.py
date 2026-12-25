"""The fault model of the bridge over the base (02 §7.4.10 and §7.5.17), in the PostgreSQL of the
CI. Rule R12 of §7.5.13.

A made-up recorder, svc-strategy, gate and simulator write some hours of rows: late, confirmed
long after their ``recorded_at``, with holes, and with a multiplier that changes. The process of
the bridge starts again, loses evaluations, sees a transaction of its own fail, and finds more
rows than the ones it prepared. The oracle is the pure library with everything visible, read again
from nothing in each evaluation, which never stops. What the base has must be what the oracle
says, and also what comes out of the record alone."""

from __future__ import annotations

import os
import random
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN
from decimal import Decimal as D
from typing import Any, Final

import psycopg
import pytest

from kbot.capa import puente as modulo
from kbot.capa.captura import Par
from kbot.capa.puente import Evaluacion, Perdida
from kbot.indicators.series import Point
from kbot.puente.gestion import Gestion, Vida, canonica, gestionar
from kbot.puente.senales import (
    VIGENCIA,
    EstadoPuente,
    Evaluado,
    Lado,
    Lectura,
    Referencia,
    SenalLeida,
    evaluar,
)
from kbot.puente.velas import DIA, HISTORIA, EstadoMinuto, Velas
from kbot.strategies.ficha import Ficha, Frames
from kbot.strategies.frames import candle_span, step_of
from kbot.strategies.recorded import CandleRow, Observation, minutes_from_rows
from kbot.strategies.rules import Check, Signal, Trail, context_open
from tests.db.test_alimento import Connect
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_puente_db import CAL, MIN, Puente, S, floor, repite, rule, same
from tests.db.test_puente_db import sin_huerfanas as sin_huerfanas
from tests.db.test_resultados import check
from tests.unit.capa.contextos import CONTEXTOS, contexto
from tests.unit.puente.datos import Prueba
from tests.unit.puente.test_velas import CARDS

pytestmark = pytest.mark.db

WORLDS = int(os.environ.get("KBOT_PUENTE_CASES", "12"))
SEED = int(os.environ.get("KBOT_PUENTE_SEED", "1"))
QUARTER: Final = timedelta(minutes=15)
FIVE: Final = timedelta(minutes=5)
HISTORY, SPAN = 480, 200  # the minutes before the first evaluation, and those of the world
LEVELS = ("H", "L", "disparo", "nivel", "inferior", "superior", "objetivo")


class Movida(Prueba):
    """A card that decides, exits and trails often: the cents of the closes say when."""

    def __init__(self, family: str) -> None:
        super().__init__()
        self.family = family

    def _punto(
        self, frames: Frames, timeframe: str, opened: datetime, at: datetime | None = None
    ) -> tuple[Point, int] | None:
        point = frames[timeframe].usable(opened, at)
        return None if point is None else (point, round(point.close * 100))

    def context(self, frames: Frames, d: int, at: datetime) -> Any:
        opened = context_open(at, step_of(self.params.context))
        seen = self._punto(frames, self.params.context, opened, at)
        return None if seen is None or seen[1] % 8 == 0 else ()

    def invalidation(self, frames: Frames, signal: Signal, open_time: datetime) -> Check | None:
        seen = self._punto(frames, "5m", open_time)
        if seen is None:
            return None
        point, cents = seen
        assert point.available_at is not None
        return Check(point.available_at, cents % 13 == 0, (candle_span(open_time, FIVE),))

    def trailing(self, frames: Frames, signal: Signal, open_time: datetime) -> Trail | None:
        seen = self._punto(frames, "5m", open_time)
        if seen is None:
            return None
        point, cents = seen
        assert point.available_at is not None
        level = point.close - signal.direction * (0.5 + cents % 7 / 4)
        return Trail(point.available_at, level, (candle_span(open_time, FIVE),))

    def time_limit(self, entry_minute: datetime) -> datetime:
        return entry_minute + 45 * MIN


MOVIDAS = (Movida("tendencia"), Movida("breakout"))


@dataclass
class Mundo:
    """What each one writes, with the instant it is confirmed."""

    inicio: datetime
    pares: tuple[Par, ...]
    velas: dict[Par, list[tuple[CandleRow | None, EstadoMinuto, datetime]]]
    observaciones: dict[Par, list[tuple[Observation, datetime]]]
    senales: list[tuple[SenalLeida, datetime]]
    evaluaciones: list[datetime]
    precios: dict[Par, dict[datetime, D]] = field(default_factory=dict)


def _paseo(
    rng: random.Random, inicio: datetime, drift: float
) -> tuple[list[tuple[CandleRow | None, EstadoMinuto, datetime]], dict[datetime, D]]:
    """The minutes of an instrument: a price that walks, and some minutes absent, discrepant,
    late, or confirmed long after they were recorded."""
    raros = {
        rng.randrange(HISTORY + SPAN): (
            rng.choice(("fila", "fila", "ausente", "discrepante", "sin_trades", "abierta")),
            rng.choice((0, 1, 7, 61)),
            rng.random() < 0.5,
        )
        for _ in range(rng.randrange(0, 16))
    }
    # a few near the end of a candle, where a decision waits for them
    for _ in range(rng.randrange(0, 6)):
        near = HISTORY + 5 * rng.randrange(SPAN // 5) + 4
        raros[near] = ("fila", rng.choice((1, 2, 7)), rng.random() < 0.5)
    price, out, closes = 100.0, [], {}
    for m in range(HISTORY + SPAN):
        opened = inicio + m * MIN
        kind, late, recorded = raros.get(m, ("fila", 0, True))
        if kind == "abierta" and rng.random() < 0.7:
            kind = "fila"
        known = opened + MIN + late * MIN + timedelta(milliseconds=rng.randrange(1_500, 9_000))
        said = known if recorded else opened + MIN + 2 * S
        fila = None
        if kind in ("fila", "discrepante"):
            close = round(price * (1 + drift + rng.uniform(-0.004, 0.004)), 2)
            high, low = max(price, close) + rng.random(), min(price, close) - rng.random()
            state = "discrepante" if kind == "discrepante" else rng.choice(
                ("cerrada_rest", "cerrada_cruzada", "cerrada_cruzada")
            )  # fmt: skip
            numbers = (D(str(round(x, 2))) for x in (price, high, low, close))
            volume = D(rng.randint(1, 50))
            fila = CandleRow(opened, *numbers, volume, volume * 100, state, said)
            price = close
        else:
            state = {
                "ausente": "ausencia_no_verificable",
                "sin_trades": "ausencia_sin_trades_probable",
                "abierta": "abierta",
            }[kind]
        estado = EstadoMinuto(opened, state, said + timedelta(milliseconds=rng.randrange(900)))
        out.append((fila, estado, max(known, estado.recorded_at)))
        closes[opened] = D(str(round(price, 2)))
    return out, closes


def _senal(
    rng: random.Random, puente: Puente, card: Ficha, par: Par, frames: Any, m: Mundo
) -> tuple[Signal, datetime]:
    """A signal near the evaluations: one of the card, or one whose context holds, if any."""
    first, last = m.inicio + (HISTORY - 40) * MIN, m.inicio + (HISTORY + SPAN - 45) * MIN
    step = step_of(card.params.signal)
    own = [
        s for s in card.signals(frames)
        if first <= s.open_time <= last and s.open_time + step < s.at
    ]  # fmt: skip
    if own and rng.random() < 0.4:
        found = rng.choice(own)
        return found, found.at
    opens = [floor(first, step) + n * step for n in range((last - first) // step)]
    every = [(o, d) for o in opens for d in ((1,) if par[0] == "SPOT" else (1, -1))]
    at = step + 20 * S
    holding = [x for x in every if card.context(frames, x[1], x[0] + at) is not None]
    # another one of the same candle, which may decide in the same X
    twins = [
        (s.open_time, s.direction)
        for s in (leida.senal for leida, _ in m.senales)
        if (s.market, s.symbol, s.timeframe) == (*par, card.params.signal)
    ]
    opened, d = rng.choice(twins if twins and rng.random() < 0.4 else holding or every)
    near = float(m.precios[par][opened - MIN])
    level = near + rng.choice((-2.0, -0.5, 0.0, 0.5, 2.0))
    signal = Signal(
        card.family,
        *par,
        card.params.signal,
        opened,
        d,
        opened + at,
        opened,
        tuple(sorted({"atr": rng.choice((0.3, 1.0, 4.0)), **dict.fromkeys(LEVELS, level)}.items())),
        (None, None),
        (None, None),
        ((opened, opened + step),),
    )
    return signal, signal.at


def mundo(rng: random.Random, puente: Puente) -> Mundo:
    ahora = floor(puente.now(), QUARTER)
    inicio = ahora - (HISTORY + SPAN) * MIN
    pares = tuple(
        puente.instrumento(kind)
        for kind in (("FUTURES", "SPOT") if rng.random() < 0.5 else ("FUTURES", "FUTURES"))
    )
    m = Mundo(inicio, pares, {}, {}, [], [])
    for par in pares:
        m.velas[par], m.precios[par] = _paseo(rng, inicio, rng.choice((-0.002, 0.0, 0.002)))
        m.observaciones[par] = [
            (Observation(inicio - DIA, puente.multiplicadores[par]), inicio - DIA)
        ]
        if par[0] == "FUTURES" and rng.random() < 0.4:
            seen = inicio + (HISTORY + rng.randrange(SPAN)) * MIN
            change = rng.choice((puente.multiplicadores[par], D("0.01")))
            m.observaciones[par].append((Observation(seen, change), seen + 3 * S))
    known: dict[tuple[Par, Ficha], Any] = {}
    once: set[tuple[Any, ...]] = set()  # what the base has once
    momentos: set[datetime] = set()
    for _ in range(rng.randrange(6, 20)):
        par, card = rng.choice(pares), rng.choice(CARDS if rng.random() < 0.3 else MOVIDAS)
        if (par, card) not in known:
            rows = [f for f, _, _ in m.velas[par] if f is not None]
            observed = [o for o, _ in m.observaciones[par]]
            minutes = minutes_from_rows(*par, rows, observed)
            known[par, card] = card.frames(minutes, downloaded_until=ahora)
        signal, at = _senal(rng, puente, card, par, known[par, card], m)
        recorded = at + timedelta(seconds=rng.choice((0.4, 0.4, 30, 700)))
        commit = rng.choice("abc") * 40
        key = (par, card, commit, signal.open_time, signal.direction)
        if key in once:
            continue
        once.add(key)
        leida = puente.leida(signal, card, recorded, commit)
        m.senales.append((leida, recorded + rng.choice((0, 0, 20, 400)) * S))
        # an evaluation where each of its execution candles may be known
        first = (signal.open_time + step_of(card.params.signal) - inicio) // MIN
        for n in range(first, first + step_of(card.params.signal) // MIN):
            if (n + 1) % (step_of(card.params.execution) // MIN) == 0 and rng.random() < 0.9:
                momentos.add(CAL.juicio(m.velas[par][n][1].recorded_at))
    for par in pares:
        for _, estado, _ in m.velas[par][HISTORY:]:
            if (estado.minute + MIN - inicio) % FIVE == timedelta(0) and rng.random() < 0.6:
                momentos.add(CAL.juicio(estado.recorded_at))
    for _ in range(rng.randrange(0, 12)):
        momentos.add(CAL.nominal_desde(inicio + rng.uniform(HISTORY, HISTORY + SPAN) * MIN))
    m.evaluaciones = sorted(e for e in momentos if e <= ahora - MIN)
    return m


@dataclass
class Oraculo:
    """The library with everything that can be seen, in a process that never stops, and in the
    decimal context of svc-strategy."""

    puente: Puente
    precios: Mapping[Par, Mapping[datetime, D]]
    estado: EstadoPuente = field(default_factory=EstadoPuente)
    vidas: dict[str, Vida] = field(default_factory=dict)

    def referencia(self, par: Par, e: datetime) -> tuple[Referencia | None, str | None]:
        """A price that the test makes up, the same for both; none in one of each nine minutes."""
        minute = floor(e, MIN) - MIN
        if (minute.minute + len(par[1])) % 9 == 0:
            return None, "sin_operaciones"
        price = self.precios[par].get(minute, D(100))
        return Referencia(price, minute, minute + S), None

    def ficha(self, leida: SenalLeida) -> Ficha:
        return self.puente.servicio.fichas[leida.version.family, leida.version.params_hash]

    def velas(self, par: Par, corte: datetime, desde: datetime) -> Velas:
        found = Velas(*par, desde, ())
        found.observar(o for o, at in self.puente.observadas[par] if at <= corte)
        rows = [f for f in self.puente.filas[par].values() if f.recorded_at <= corte]
        states = [s for s in self.puente.estados[par].values() if s.recorded_at <= corte]
        found.leer(rows, states, corte)
        return found

    def evalua(
        self, e: datetime, rho: datetime, sin_leer: Iterable[str]
    ) -> tuple[Evaluado, dict[str, Gestion]]:
        puente, corte = self.puente, CAL.corte(e)
        known = {*self.estado.pendientes, *self.estado.terminales, *puente.terminadas}
        nuevas = tuple(
            s
            for s in puente.escritas.values()
            if s.recorded_at <= corte
            and s.senal.at >= corte - VIGENCIA
            and s.signal_id not in {*known, *sin_leer}
        )
        desde = floor(corte - VIGENCIA, DIA) - HISTORIA
        velas = {par: self.velas(par, corte, desde) for par in puente.pares}
        lados = {
            par: Lado(velas[par], self.referencia(par, e)[0], dict(puente.liberadas))
            for par in puente.pares
        }
        fichas = {
            (s.version.family, s.version.params_hash, s.version.code_commit): self.ficha(s)
            for s in puente.escritas.values()
        }
        out = evaluar(self.estado, Lectura(e, rho, nuevas, lados), fichas, CAL)
        gestiones = {}
        for position, abierta in sorted(puente.abiertas.items()):
            vida = self.vidas.setdefault(position, puente.nacidas[position])
            card, held = self.ficha(vida.leida), velas[abierta.par]
            gestiones[position] = gestionar(
                vida, card, abierta.cantidad, abierta.stop, held, e, rho, corte
            )
        self.estado = out.estado
        self.vidas = {p: g.vida for p, g in gestiones.items()}
        puente.terminadas.update(r.signal_id for r in out.resultados)
        return out, gestiones


def comparado(
    puente: Puente, e: datetime, done: Evaluacion, out: Evaluado, gestiones: Mapping[str, Gestion]
) -> None:
    """What the base has of an evaluation is what the oracle says."""
    same("the results", done.resultados, out.resultados)
    recorded = puente.registrada(e)
    states = {s: "pendiente" for s in out.registro.senales}
    states |= {r.signal_id: r.estado for r in out.resultados}
    same("the states of the signals", recorded.senales, states)
    effects = [
        ("cierre" if x.intent.kind == "cierre" else "acercar_stop", x.clave, p, x.canonica, None)
        for p, g in sorted(gestiones.items())
        for x in g.efectos
    ]
    effects += [
        ("entrada", x.clave, None, canonica(x.intent), x.plazo) for x in out.entradas
    ]  # fmt: skip
    same("the effects", recorded.efectos, effects)
    same("what the gate is asked", [(p.clase, p.clave) for p in done.pedidos],
         [(kind, key) for kind, key, *_ in effects])  # fmt: skip
    looked = {
        (p, kind, opened) for p, g in gestiones.items() for kind, opened in g.lectura.comprobadas
    }
    same("the cursors", recorded.cursores, looked)
    read = {
        p: (g.lectura.faltan, g.lectura.comprobadas, g.lectura.sin_precio,
            None if g.lectura.vistas is None else (g.lectura.vistas.huecos,
                                                   g.lectura.vistas.sha256))
        for p, g in gestiones.items()
        if g.lectura.faltan or g.lectura.comprobadas or g.lectura.sin_precio
    }  # fmt: skip
    same("the manifests", recorded.manifiestos, read)
    same("the eligible sets", recorded.elegibles, list(out.registro.elegibles))


def recuperada(puente: Puente) -> None:
    """Another process takes from the base the state that this one keeps."""
    kept, found = puente.memoria, puente.recupera()
    assert kept.estado is not None and found.estado is not None

    def suelta(estado: EstadoPuente) -> EstadoPuente:
        """Its occupations without their ends, and without those that nobody can ask for."""
        corte = CAL.corte(estado.ultima) if estado.ultima else None
        held: defaultdict[Par, list[Any]] = defaultdict(list)
        for par, occupied in estado.ocupaciones.items():
            for o in occupied:
                end = puente.liberadas.get(o.clave)
                if end is None or corte is None or end > corte:
                    held[par].append(replace(o, hasta=None))
        return replace(estado, ocupaciones={par: tuple(o) for par, o in held.items()})

    same("the state of the base", suelta(found.estado), suelta(kept.estado))
    both = {p: v for p, v in kept.vidas.items() if p in puente.abiertas}
    same("the lives of the base", {p: found.vidas[p] for p in both}, both)


class Partida:
    """One world, played evaluation by evaluation."""

    def __init__(self, rng: random.Random, puente: Puente) -> None:
        self.rng, self.puente, self.mundo = rng, puente, mundo(rng, puente)
        self.oraculo = Oraculo(puente, self.mundo.precios)
        self.hecho: Counter[str] = Counter()
        self.por_confirmar = sorted(
            [
                (at, n, "vela", par, (fila, estado))
                for par, rows in self.mundo.velas.items()
                for n, (fila, estado, at) in enumerate(rows)
            ]
            + [
                (at, n, "observacion", par, o)
                for par, seen in self.mundo.observaciones.items()
                for n, (o, at) in enumerate(seen)
            ]
            + [(at, n, "senal", ("", ""), s) for n, (s, at) in enumerate(self.mundo.senales)],
            key=lambda x: (x[0], x[2], x[3], x[1]),
        )
        self.preparada: datetime | None = None

    def confirma(self, until: datetime) -> bool:
        """What is confirmed by ``until`` is in the base. Whether there was any."""
        n = 0
        while n < len(self.por_confirmar) and self.por_confirmar[n][0] <= until:
            n += 1
        now, self.por_confirmar = self.por_confirmar[:n], self.por_confirmar[n:]
        rows: defaultdict[Par, list[Any]] = defaultdict(list)
        for at, _, kind, par, what in now:
            if kind == "vela":
                rows[par].append(what)
            elif kind == "observacion":
                self.puente.observa(par, what, at)
            else:
                self.puente.escribe(what)
        for par, found in rows.items():
            self.puente.graba(par, found)
        return bool(now)

    def suerte(self, a: datetime, b: datetime) -> None:
        """What the gate and the simulator do between two instants with what was asked for."""
        rng, puente = self.rng, self.puente
        at = a + rng.random() * (b - a)
        for clave in sorted(puente.en_vuelo):
            if rng.random() < 0.6:
                how = rng.choice(
                    ("rechaza", "deniega", "vence", "cancela", "abre", "abre", "abre", "abre")
                )
                self.hecho[how] += 1
                getattr(puente, how)(clave, at, rng)
        for position, abierta in sorted(puente.abiertas.items()):
            asked = puente.pedidas.pop(position, [])
            closes = [i for i in asked if i.kind == "cierre"]
            for intent in asked:
                if intent.kind == "acercar_stop" and rng.random() < 0.7:
                    puente.mueve(position, intent.new_stop, intent.intent_id, at)
                    self.hecho["mueve"] += 1
            if (closes and rng.random() < 0.8) or rng.random() < 0.03:
                puente.cierra(position, at)
                self.hecho["cierra"] += 1
            elif abierta.cantidad > 1 and rng.random() < 0.05:
                puente.recorta(position, abierta.cantidad - 1)
                self.hecho["recorta"] += 1

    def juega(self) -> None:
        rng, puente = self.rng, self.puente
        before = self.mundo.inicio + HISTORY * MIN - 5 * MIN
        for e in self.mundo.evaluaciones:
            if rng.random() < 0.12:  # the process was down
                continue
            self.confirma(CAL.corte(e) + rng.uniform(0, 8) * S)
            self.suerte(before, e)
            before = e
            if rng.random() < 0.08:
                puente.reinicia()
                self.preparada = None
                self.hecho["reinicio"] += 1
            if self.preparada is None or rng.random() < 0.85:
                puente.prepara(e)
                self.preparada = e
            else:
                self.hecho["sin_preparar"] += 1
            more = rng.random() < 0.5 and self.confirma(e + rng.uniform(0, 4) * S)
            if rng.random() < 0.06:
                puente.falla(e)
                self.hecho["falla"] += 1
            self.evalua(e, whole=self.preparada == e and not more)

    def evalua(self, e: datetime, whole: bool) -> None:
        puente, loaded = self.puente, set(self.puente.memoria.velas)
        done = puente.evalua(e)
        if isinstance(done, Perdida):
            check("R12", not whole and done.motivo == "sin_cargar", f"{e}: {done}")
            check("R12", not puente.hay(e), "a lost evaluation is recorded")
            self.hecho["perdida"] += 1
            return
        if whole:
            same("what it leaves unread", done.sin_cargar, ())
        for signal_id in done.sin_cargar:
            par = puente.escritas[signal_id].senal.market, puente.escritas[signal_id].senal.symbol
            check("R12", par not in loaded or par in puente.cambiadas(e), f"{signal_id} unread")
        with contexto(28, ROUND_HALF_EVEN, False):
            out, gestiones = self.oraculo.evalua(e, done.rho, done.sin_cargar)
        comparado(puente, e, done, out, gestiones)
        puente.pide(out, gestiones)
        recuperada(puente)
        self.hecho["evaluadas"] += 1
        self.hecho.update(r.estado for r in out.resultados)
        self.hecho.update(x.intent.kind for g in gestiones.values() for x in g.efectos)


@pytest.fixture
def referencias(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The prices of the oracle for the layer, which reads its own from the feed."""
    held: dict[str, Any] = {}

    def corte(conn: psycopg.Connection, at: datetime) -> Any:
        return modulo.alimento.Corte(7, at)

    def referencia(conn: psycopg.Connection, corte: Any, par: Par, L: Any, V: Any) -> Any:
        return held["oraculo"].referencia(par, held["e"])

    monkeypatch.setattr(modulo.alimento, "corte", corte)
    monkeypatch.setattr(modulo.alimento, "referencia", referencia)
    return held


def test_the_bridge_of_the_base_is_the_one_of_the_library(
    admin: psycopg.Connection, connect: Connect, referencias: dict[str, Any]
) -> None:
    hecho: Counter[str] = Counter()
    with connect("kbot_risk") as service:
        for n in range(WORLDS):
            rng = random.Random(f"{SEED}:{n}")
            puente = Puente(admin, service, (*CARDS, *MOVIDAS))
            partida = Partida(rng, puente)
            referencias["oraculo"] = partida.oraculo
            puente.antes = lambda e: referencias.update(e=e)
            with contexto(*rng.choice(CONTEXTOS)), rule(f"world {SEED}:{n}"):
                partida.juega()
            with rule(f"world {SEED}:{n}"):
                repite(puente)
                puente.interes()
            hecho += partida.hecho
    print(dict(sorted(hecho.items())))
    if WORLDS >= 10:  # what is rare has its own tests
        for kind in ("evaluadas", "decidida", "tarde", "no_evaluada", "abre", "cierra", "reinicio",
                     "falla", "sin_preparar"):  # fmt: skip
            check("R12", hecho[kind] > 0, f"no world has any {kind}")
