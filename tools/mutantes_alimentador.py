"""Mutation testing of the recorder's adapter to its feed (F5-E3c c2, 02 §7.3.13): it puts
back, one at a time, the bugs of rules R7 to R14 in ``kbot.ingest.alimentador``, in the
feed step of ``kbot.ingest.service`` and in ``kbot.ingest.contraste`` (the check against the
REST candles, F5E3C2-02), and checks that the tests catch each one by its rule.

The classification and the two measures are those of ``tools/mutantes_alimento.py``:

* ``fijas``: the fixed cases (``tests/unit/ingest/test_alimentador.py``, the R10 and R14
  cases of ``tests/unit/ingest/test_service.py`` and ``tests/unit/ingest/test_contraste.py``);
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
CONTRAST = REPO / "src" / "kbot" / "ingest" / "contraste.py"
FIXED = [
    "tests/unit/ingest/test_alimentador.py",
    "tests/unit/ingest/test_service.py",
    "tests/unit/ingest/test_contraste.py",
    "-k",
    "r7 or r8 or r9 or r10 or r11 or r12 or r13 or r14",
]
SEARCH = ["tests/unit/ingest/test_alimentador_averias.py"]


def _a(label: str, rule: str, old: str, new: str) -> Mutant:
    return Mutant(label, rule, (Edit(ADAPTER, old, new),))


def _s(label: str, rule: str, old: str, new: str) -> Mutant:
    return Mutant(label, rule, (Edit(SERVICE, old, new),))


def _c(label: str, rule: str, old: str, new: str) -> Mutant:
    return Mutant(label, rule, (Edit(CONTRAST, old, new),))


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
        "        self._feed_failures = 0\n        await self._check_minutes(now)\n",
        "        await self._check_minutes(now)\n",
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
        "        self._feed_failures = 0\n        await self._check_minutes(now)\n",
        "        self._feed_failures = 0\n        await self._check_minutes(now)\n"
        "        core = self._require_core()\n"
        "        keep = self._universe_keys | self.alimentador.feed.cubiertos\n"
        "        if any((s.market, s.symbol) not in keep for s in core.specs):\n"
        "            kept = [s for s in core.specs if (s.market, s.symbol) in keep]\n"
        "            core.apply_universe(kept, now)\n"
        "            self.restart_streams = True\n",
    ),
    # R11, the cut of a minute: its two anchors and the higher one
    _c(
        "R11 el corte de la vela tras una marca igual",
        "R11",
        "if b.hasta >= vela.recorded_at]",
        "if b.hasta > vela.recorded_at]",
    ),
    _c(
        "R11 el corte sin el lote de la cobertura",
        "R11",
        "        return max(self.corte_vela, self.corte_cobertura)",
        "        return self.corte_vela",
    ),
    _c(
        "R11 la última cobertura del minuto",
        "R11",
        "    anchors = (min(after), min(covering))",
        "    anchors = (min(after), max(covering))",
    ),
    _c(
        "R11 un cierre en el final del minuto lo deja sin cubrir",
        "R11",
        "or closed >= end)",
        "or closed > end)",
    ),
    _c(
        "R11 una cobertura desde dentro del minuto lo cubre",
        "R11",
        "and c.desde <= vela.minute",
        "and c.desde < vela.minute + MINUTO",
    ),
    _c(
        "R11 la huella del lote de la vela",
        "R11",
        "    return Corte(*anchors, by_id[max(anchors)].sha256)",
        "    return Corte(*anchors, by_id[anchors[0]].sha256)",
    ),
    # R12, the minutes left out (S29)
    _c(
        "R12 la desconexión sin el retraso L",
        "R12",
        "floor_to(a - L, MINUTO) <= minute",
        "floor_to(a, MINUTO) <= minute",
    ),
    _c(
        "R12 una desconexión de después del corte",
        "R12",
        "    spans = [(a, r) for a, r, batch in desconexiones if batch <= hasta_lote]",
        "    spans = [(a, r) for a, r, batch in desconexiones]",
    ),
    _c(
        "R12 sin los intervalos perdidos",
        "R12",
        "    spans += [b.lost for b in lotes if b.lost is not None and b.batch_id <= hasta_lote]\n",
        "",
    ),
    _c(
        "R12 sin el minuto de r",
        "R12",
        "<= minute <= floor_to(r, MINUTO)",
        "<= minute < floor_to(r, MINUTO)",
    ),
    _c(
        "R12 un minuto fuera se comprueba",
        "R12",
        "        return Comprobacion(vela, cut, None)",
        "        return Comprobacion(vela, cut, contraste(vela, operaciones, cut.lote))",
    ),
    # R13, the check: exact, by M and sequence as numbers, with every reason
    _c(
        "R13 por secuencia antes que por M",
        "R13",
        "            keyed.append(((int(first.kucoin_time), sequence), first))",
        "            keyed.append(((sequence, int(first.kucoin_time)), first))",
    ),
    _c(
        "R13 la secuencia como texto",
        "R13",
        "            keyed.append(((int(first.kucoin_time), sequence), first))",
        "            keyed.append(((int(first.kucoin_time), str(sequence)), first))",
    ),
    _c(
        "R13 operaciones de después del corte",
        "R13",
        "        if batch <= hasta_lote and (o.market",
        "        if True and (o.market",
    ),
    _c(
        "R13 el minuto con su final",
        "R13",
        "        return start <= int(o.kucoin_time) < end\n",
        "        return start <= int(o.kucoin_time) <= end\n",
    ),
    _c(
        "R13 la ventana otra vez en la función",
        "R13",
        "        if batch <= hasta_lote and (o.market, o.symbol) == (vela.market, vela.symbol):\n",
        "        if (\n"
        "            batch <= hasta_lote\n"
        "            and (o.market, o.symbol) == (vela.market, vela.symbol)\n"
        "            and o.recibido >= vela.minute - VENTANA\n"
        "        ):\n",
    ),
    _c(
        "R13 la suma en el contexto del llamador",
        "R13",
        "    with localcontext(EXACTO):\n        return _contraste(",
        "    if True:\n        return _contraste(",
    ),
    _c(
        "R13 una versión distinta no es una contradicción",
        "R13",
        "        contradictory = contradictory or len(seen) > 1\n",
        "",
    ),
    _c(
        "R13 la contradicción solo por el precio",
        "R13",
        "        seen = {(int(o.kucoin_time), Decimal(o.price), Decimal(o.size), o.side)"
        " for o in rows}\n",
        "        seen = {Decimal(o.price) for o in rows}\n",
    ),
    _c(
        "R13 las versiones de otro minuto no cuentan",
        "R13",
        "Decimal(o.size), o.side) for o in rows}\n",
        "Decimal(o.size), o.side) for o in rows if inside(o)}\n",
    ),
    _c(
        "R13 otro instrumento",
        "R13",
        "        if batch <= hasta_lote and (o.market, o.symbol) == (vela.market, vela.symbol):\n",
        "        if batch <= hasta_lote:\n",
    ),
    _c(
        "R13 una secuencia repetida cuenta dos veces",
        "R13",
        "            versions.setdefault(int(o.sequence), []).append(o)\n",
        "            versions.setdefault((int(o.sequence), o.recibido), [])"
        ".append(o)  # type: ignore\n",
    ),
    _c(
        "R13 de una secuencia repetida, la última leída",
        "R13",
        "        first = min(rows, key=lambda o: (o.recibido, o.orden))\n",
        "        first = max(rows, key=lambda o: (o.recibido, o.orden))\n",
    ),
    _c(
        "R13 sin rest_sin_feed",
        "R13",
        '        if vela.volume > 0:\n            reasons.append("rest_sin_feed")',
        '        if False:\n            reasons.append("rest_sin_feed")',
    ),
    _c(
        "R13 sin feed_sin_rest",
        "R13",
        '    if vela.volume == 0:\n        reasons.append("feed_sin_rest")\n',
        "",
    ),
    _c(
        "R13 sin el volumen",
        "R13",
        '    if LADOS * volume != vela.volume:\n        reasons.append("volumen")\n',
        "",
    ),
    _c(
        "R13 el volumen de una vela cuenta cada operación una vez",
        "R13",
        "LADOS = 2\n",
        "LADOS = 1\n",
    ),
    _c(
        "R13 la apertura por precio",
        "R13",
        "    found = (prices[0], max(prices), min(prices), prices[-1])",
        "    found = (min(prices), max(prices), min(prices), prices[-1])",
    ),
    # R10, the promise at a start: the last switch, the open altas, the universe only
    _s(
        "R10 la promesa desde la medianoche aunque el cambio fuera de hora sea después",
        "R10",
        "        switched = max([day, *(e.evaluated_at for e in entries"
        " if e.evaluated_at > day)])\n",
        "        switched = day\n",
    ),
    _s(
        "R10 sin las altas abiertas que prometen",
        "R10",
        "        promised |= {(a.market, a.symbol) for a in start.abiertas"
        " if a.interest_id in promises}\n",
        "",
    ),
    _s(
        "R10 la evaluación da profundidad 50 fuera del universo",
        "R10",
        "e.l50_candidate and e.in_universe) for e in members]",
        "e.l50_candidate) for e in members]",
    ),
    # R14, the recorder checks after its batches, each minute once
    _s(
        "R14 sin comprobaciones tras el lote",
        "R14",
        "        self._feed_failures = 0\n        await self._check_minutes(now)\n",
        "        self._feed_failures = 0\n",
    ),
    _s(
        "R14 un importe que no es un número para el grabador",
        "R14",
        "                except (ArithmeticError, ValueError) as exc:\n",
        "                except psycopg.Error as exc:\n",
    ),
    _s(
        "R14 una vela inválida se vuelve a leer",
        "R14",
        '                if said in ("fuera", "sin_corte", "invalida"):\n',
        '                if said in ("fuera", "sin_corte"):\n',
    ),
    _s(
        "R14 un minuto fuera se vuelve a leer",
        "R14",
        "                    self._unchecked.add((vela.market, vela.symbol, vela.minute))\n",
        "                    pass\n",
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
