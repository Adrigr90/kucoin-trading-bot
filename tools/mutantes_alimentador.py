"""Mutation testing of the recorder's adapter to its feed (F5-E3c c2, 02 §7.3.13): it puts
back, one at a time, the bugs of rules R7 to R10 in ``kbot.ingest.alimentador`` and in the
feed step of ``kbot.ingest.service``, and checks that the tests catch each one by its rule.

The classification and the two measures are those of ``tools/mutantes_alimento.py``:

* ``fijas``: the fixed cases (``tests/unit/ingest/test_alimentador.py`` and the R10 cases of
  ``tests/unit/ingest/test_service.py``);
* ``azar``: the fault model (``tests/unit/ingest/test_alimentador_averias.py``),
  ``--repeat`` times, without shrinking.

Usage, from the repository root (it restores every file it touches; never while another test
runs on the same checkout)::

    python -m tools.mutantes_alimentador [--examples N] [--repeat N] [--only TEXT ...]
"""

from __future__ import annotations

from pathlib import Path

from tools import mutantes_alimento as feed_tool
from tools.mutantes_riesgo import Edit, Mutant

REPO = Path(__file__).resolve().parents[1]
ADAPTER = REPO / "src" / "kbot" / "ingest" / "alimentador.py"
SERVICE = REPO / "src" / "kbot" / "ingest" / "service.py"
FIXED = [
    "tests/unit/ingest/test_alimentador.py",
    "tests/unit/ingest/test_service.py",
    "-k",
    "r7 or r8 or r9 or r10",
]
SEARCH = ["tests/unit/ingest/test_alimentador_averias.py"]


def _a(label: str, rule: str, old: str, new: str) -> Mutant:
    return Mutant(label, rule, (Edit(ADAPTER, old, new),))


def _s(label: str, rule: str, old: str, new: str) -> Mutant:
    return Mutant(label, rule, (Edit(SERVICE, old, new),))


MUTANTS = [
    # R7, what each message gives
    _a(
        "R7 un mensaje no es prueba de vida",
        "R7",
        "        self._give(Prueba(market, received_at))\n        try:",
        "        try:",
    ),
    _a(
        "R7 un control no es prueba de vida",
        "R7",
        '        self._give(Prueba(market, self._leer(as_utc(at, "at"))))',
        '        self._leer(as_utc(at, "at"))',
    ),
    _a(
        "R7 lo que no da fila no es una anomalía",
        "R7",
        "            self.anomalias += 1\n            return",
        "            return",
    ),
    _a(
        "R7 una vela no da fila pero tampoco anomalía",
        "R7",
        "        raise _SinFila  # a candle",
        "        return None  # a candle",
    ),
    _a(
        "R7 un libro sin suscripción vale",
        "R7",
        "            return Libro(market, symbol, depth, received_at, False, "
        'reason="not subscribed")',
        "            pass",
    ),
    _a(
        "R7 el mismo libro otra vez da otra fila",
        "R7",
        "        if last is not None and sequence == last:",
        "        if False:",
    ),
    _a(
        "R7 la secuencia mayor no avanza",
        "R7",
        "                greatest = snapshot.sequence",
        "                pass",
    ),
    _a(
        "R7 un libro incoherente avanza la secuencia",
        "R7",
        "        if snapshot.consistent:\n            if greatest",
        "        if True:\n            if greatest",
    ),
    _a(
        "R7 dos filas de una clave en una lectura llevan el mismo orden",
        "R7",
        "        orden = self._ordenes.get(key, 0)",
        "        orden = 0",
    ),
    _a(
        "R7 la segunda fila de una clave en una lectura sustituye a la primera",
        "R7",
        "        self._give(replace(row, orden=orden) if orden else row)",
        "        if not orden:\n            self._give(row)",
    ),
    _a(
        "R7 un libro mal formado recuerda su secuencia",
        "R7",
        "            self._books[key] = (greatest, latest, None)",
        "            self._books[key] = (greatest, latest, sequence)",
    ),
    _a(
        "R7 un libro que la base no guarda se pierde como anomalía",
        "R7",
        "    except AlimentoError:\n        return Libro(",
        "    except AlimentoError:\n        raise\n        return Libro(",
    ),
    _a(
        "R9 una lectura anterior a la última pasa",
        "R9",
        "        last = max((r for r in (self._lectura, self._frontera) if r is not None), "
        "default=None)",
        "        last = self._frontera",
    ),
    _a(
        "R9 una lectura no se compara con la frontera",
        "R9",
        "        last = max((r for r in (self._lectura, self._frontera) if r is not None), "
        "default=None)",
        "        last = self._lectura",
    ),
    _s(
        "R9 el estado da la hora del suceso y no la lectura",
        "R9",
        "            self.alimentador.estado(market, state, at, detail, told)",
        "            self.alimentador.estado(market, state, at, detail, max(told, at))",
    ),
    _a(
        "R9 una frontera anterior a la anterior pasa",
        "R9",
        "        if self._frontera is not None and reading < self._frontera:",
        "        if False:",
    ),
    _a(
        "R9 la frontera se compara con la última lectura de los flujos",
        "R9",
        '        now = self._paso(as_utc(now, "now"))',
        '        now = self._leer(as_utc(now, "now"))',
    ),
    _a(
        "R9 el fin de una parada se compara con la última lectura de los flujos",
        "R9",
        'self._paso(as_utc(end, "end"))',
        'self._leer(as_utc(end, "end"))',
    ),
    # R8, disconnections and reconnections
    _a(
        "R8 una caída se escribe aunque ya estuviera caída",
        "R8",
        "        if up is None:\n            return  # already down",
        "        if up is None:\n            up = at  # already down",
    ),
    _a(
        "R8 la caída empieza antes de conectar",
        "R8",
        "        began = max(at, up)",
        "        began = at",
    ),
    _a(
        "R8 la parada empieza en su inicio y no en la última prueba",
        "R8",
        "            began = min(start, alive) if alive is not None else start",
        "            began = start",
    ),
    _a(
        "R8 la parada no vuelve a conectar",
        "R8",
        "            self._open(market, end)",
        "            self._up[market] = None",
    ),
    _a(
        "R8 la parada olvida las conexiones",
        "R8",
        "            if self._up[market] is None:\n                continue",
        "            if True:\n                continue",
    ),
    _a(
        "R8 una reconexión no llega al alimento",
        "R8",
        "        self.feed.reconexion(market, at)",
        "        pass",
    ),
    _a(
        "R7 una reconexión no empieza una suscripción nueva de sus libros",
        "R7",
        "            del self._books[key]",
        "            pass",
    ),
    _a(
        "R8 conectar no cuenta como última prueba",
        "R8",
        "        self._alive[market] = at\n        self.feed",
        "        self.feed",
    ),
    # R9, the frontier and the clock
    _a(
        "R9 la frontera de un solo mercado",
        "R9",
        "        for market in MARKETS:\n            self.feed.frontera(market, now)",
        '        self.feed.frontera("SPOT", now)',
    ),
    # R10, the feed step of the service
    _s(
        "R10 da el lote por escrito antes de escribirlo",
        "R10",
        "                await self._db(\n"
        "                    self.sink.write_feed, lote, "
        "on_success=lambda: feeder.feed.escrito(lote)\n"
        "                )",
        "                feeder.feed.escrito(lote)\n"
        "                await self._db(self.sink.write_feed, lote)",
    ),
    _s(
        "R10 el interés no llega al alimento",
        "R10",
        "            feeder.feed.interes(altas, bajas)",
        "            pass",
    ),
    _s(
        "R10 se para al primer lote no escrito",
        "R10",
        "            if self._feed_failures >= FEED_RETRY_LIMIT:",
        "            if True:",
    ),
    _s(
        "R10 nunca se para",
        "R10",
        "            if self._feed_failures >= FEED_RETRY_LIMIT:",
        "            if False:",
    ),
    _s(
        "R10 la cuenta de fallos no vuelve a cero",
        "R10",
        "        self._feed_failures = 0\n\n    def _with_needed",
        "        pass\n\n    def _with_needed",
    ),
    _s(
        "R10 la parada no llega al alimento",
        "R10",
        "            self.alimentador.parada(start, end)",
        "            pass",
    ),
    _s(
        "R10 un control no llega al alimento",
        "R10",
        "            self.alimentador.control(market, at)",
        "            pass",
    ),
    _s(
        "R10 sin límite de tiempo para lo retenido",
        "R10",
        "        if held > FEED_MAX_ROWS or age > FEED_MAX_HELD_SECONDS:",
        "        if held > FEED_MAX_ROWS:",
    ),
    _s(
        "R10 sin límite de filas retenidas",
        "R10",
        "        if held > FEED_MAX_ROWS or age > FEED_MAX_HELD_SECONDS:",
        "        if age > FEED_MAX_HELD_SECONDS:",
    ),
    _s(
        "R10 el límite no se comprueba mientras el paso espera",
        "R10",
        "                    _supervise(streams, watchdog)\n                    self._feed_guard()",
        "                    _supervise(streams, watchdog)",
    ),
    _s(
        "R10 una frontera repetida da una marca nueva",
        "R10",
        "        if now > self._feed_marks[-1][0]:  # a repeated frontier keeps its oldest mark",
        "        if now >= self._feed_marks[-1][0]:  # a repeated frontier keeps its oldest mark",
    ),
    _s(
        "R10 la edad se cuenta desde el último paso",
        "R10",
        "            age = self._monotonic() - marks[max(latest - 1, 0)][1]",
        "            age = self._monotonic() - marks[max(len(marks) - 2, 0)][1]",
    ),
    _s(
        "R10 la edad se cuenta desde el paso de la fila y no desde el anterior",
        "R10",
        "marks[max(latest - 1, 0)][1]",
        "marks[max(latest, 0)][1]",
    ),
    _s(
        "R10 las marcas se recortan hasta la fila más antigua",
        "R10",
        "        keep = (oldest if oldest is not None else marks[-1][0]) - ANILLO",
        "        keep = marks[-1][0]",
    ),
    _s(
        "R10 al salir del universo se deja de grabar lo cubierto",
        "R10",
        "        if self.alimentador is None:\n            return specs\n        feed =",
        "        if True:\n            return specs\n        feed =",
    ),
    _s(
        "R10 al arrancar no se graba lo cubierto fuera del universo",
        "R10",
        "        specs = await self._reference(entries, listings, now, needed)",
        "        specs = await self._reference(entries, listings, now)",
    ),
    _s(
        "R10 al arrancar sin la promesa de las coberturas",
        "R10",
        "l50=s.l50 or (s.market, s.symbol) in promised) for s in specs]",
        "l50=s.l50) for s in specs]",
    ),
    _s(
        "R10 el cubierto fuera del universo conserva la profundidad que tenía",
        "R10",
        "        out = [replace(s, l50=False) for s in kept]",
        "        out = kept",
    ),
    _s(
        "R10 a medianoche sin la promesa de las coberturas",
        "R10",
        "replace(s, l50=s.l50 or (s.market, s.symbol) in promised) for s in [*specs, *out]",
        "replace(s, l50=s.l50) for s in [*specs, *out]",
    ),
    _s(
        "R10 el alimento no sabe qué instrumentos tienen profundidad 50",
        "R10",
        "                l50=((s.market, s.symbol) for s in specs if s.l50),",
        "                l50=(),",
    ),
    _s(
        "R10 el día se cierra solo con los miembros",
        "R10",
        "                self._closing[day] = set(members) | set(traded)",
        "                self._closing[day] = set(members)",
    ),
    _s(
        "R10 al arrancar se suelta lo grabado hoy fuera del universo",
        "R10",
        "            frozenset(traded) - self._universe_keys",
        "            frozenset()",
    ),
    _s(
        "R10 al arrancar cuenta lo grabado el día anterior",
        "R10",
        "        traded = await self._db(self.sink.traded_instruments, day, now)",
        "        traded = await self._db(self.sink.traded_instruments, day - DAY, now)",
    ),
    _s(
        "R10 tras la última baja se suelta antes de medianoche",
        "R10",
        "        self._feed_failures = 0\n\n",
        "        self._feed_failures = 0\n"
        "        core = self._require_core()\n"
        "        keep = self._universe_keys | self.alimentador.feed.cubiertos\n"
        "        if any((s.market, s.symbol) not in keep for s in core.specs):\n"
        "            kept = [s for s in core.specs if (s.market, s.symbol) in keep]\n"
        "            core.apply_universe(kept, now)\n"
        "            self.restart_streams = True\n\n",
    ),
]


def main(argv: list[str] | None = None) -> int:
    feed_tool.MUTANTS = MUTANTS
    feed_tool.FIXED = FIXED
    feed_tool.SEARCH = SEARCH
    feed_tool.__doc__ = __doc__
    return feed_tool.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
