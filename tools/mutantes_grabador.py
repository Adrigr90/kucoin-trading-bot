"""Mutation testing of the recorder that does not cut its data at midnight (F5-E3d, 02 §7.6):
it puts back, one at a time, the bugs of rules G1 to G4 in the stream of ``kbot.kucoin.ws``, in
the recorder (``kbot.ingest.core``, ``service``, ``alimento`` and ``alimentador``) and in
``kbot.ingest.tasas``, and checks that the tests catch each one by its rule.

The classification and the two measures are those of ``tools/mutantes_alimento.py``:

* ``fijas``: the fixed cases of the tests of these rules;
* ``azar``: their Hypothesis tests, ``--repeat`` times, without shrinking.

Usage, from the repository root (it restores every file it touches; never while another test
runs on the same checkout)::

    python -m tools.mutantes_grabador [--repeat N] [--only TEXT ...]
"""

from __future__ import annotations

import re
from pathlib import Path

from tools import mutantes_alimento as feed_tool
from tools.mutantes_riesgo import Edit, Mutant

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "kbot"
STREAM = SRC / "kucoin" / "ws.py"
CORE = SRC / "ingest" / "core.py"
SERVICE = SRC / "ingest" / "service.py"
FEED = SRC / "ingest" / "alimento.py"
ADAPTER = SRC / "ingest" / "alimentador.py"
RATES = SRC / "ingest" / "tasas.py"
BUDGET = SRC / "kucoin" / "ratelimit.py"
CHANGE = "tests/unit/kucoin/test_ws_change.py"
UNIVERSE = "tests/unit/ingest/test_universo_sin_corte.py"
SETTLED = "tests/unit/ingest/test_tasas.py"
RUN = "tests/unit/ingest/test_service_run.py"
SEARCH = [
    f"{CHANGE}::test_the_exchange_ends_with_the_last_list_whatever_happens",
    f"{CHANGE}::test_each_session_ends_at_its_minute_and_never_reaches_its_limit",
    f"{UNIVERSE}::test_only_what_changes_has_a_gap",
    f"{SETTLED}::test_each_rate_comes_with_the_first_question_after_it_appears",
]
FIXED = [
    CHANGE,
    UNIVERSE,
    SETTLED,
    f"{RUN}::test_a_change_of_universe_keeps_the_connections_open",
    f"{RUN}::test_a_connection_that_comes_back_during_the_step_of_a_change_has_the_new_list",
    f"{RUN}::test_each_connection_is_renewed_far_from_what_happens_on_the_hour",
    *(f"--deselect={test}" for test in SEARCH),
]
RULES_G = re.compile(r"^(G\d+(?:, G\d+)*) \| (.*)")


def _m(path: Path, label: str, rule: str, old: str, new: str) -> Mutant:
    return Mutant(label, rule, (Edit(path, old, new),))


MUTANTS = [
    # G1, the ones that stay lose nothing
    _m(
        SERVICE,
        "G1 el cambio de universo cierra las conexiones",
        "G1",
        "            if stream is None:\n",
        "            if stream is not None:\n"
        "                await _close_streams([stream])\n"
        "            if True:\n",
    ),
    Mutant(
        "G1 la conexión recibe la lista nueva al acabar el paso",
        "G1",
        (
            Edit(
                SERVICE,
                "                    stream.stream.change(subscriptions)\n",
                "                    pass\n",
            ),
            Edit(
                SERVICE,
                "            if stream is None:\n",
                "            if stream is not None:\n"
                "                stream.stream.change(subscriptions)\n"
                "            else:\n",
            ),
        ),
    ),
    _m(
        SERVICE,
        "G1 un cambio tardío se cuenta desde medianoche",
        "G1",
        "        changed = self._apply_universe(specs, now)\n",
        "        changed = self._apply_universe(specs, floor_to(now, DAY))\n",
    ),
    _m(
        SERVICE,
        "G1 un mercado sin instrumentos deja su conexión abierta",
        "G1",
        "            if stream is not None and not subscriptions:\n",
        "            if stream is not None and not subscriptions and False:\n",
    ),
    _m(
        STREAM,
        "G1 un cambio vuelve a pedir todo",
        "G1",
        "        leave = [s for s in confirmed if s not in wanted]\n",
        "        leave = [s for s in confirmed if s not in wanted or not self._settled]\n",
    ),
    Mutant(
        "G1 los que siguen se dan de baja y de alta",
        "G1",
        (
            Edit(
                CORE,
                "            if spec == instrument.spec:\n",
                "            if spec == instrument.spec and at.minute:\n",
            ),
            Edit(
                CORE,
                "            if spec is not None"
                " and replace(instrument.spec, l50=spec.l50) == spec:\n",
                "            same = spec == instrument.spec\n"
                "            if spec and not same"
                " and replace(instrument.spec, l50=spec.l50) == spec:\n",
            ),
        ),
    ),
    _m(
        CORE,
        "G1 el que solo cambia de libro se da de baja y de alta",
        "G1",
        "            if spec is not None and replace(instrument.spec, l50=spec.l50) == spec:\n",
        "            if spec is not None and spec == instrument.spec:\n",
    ),
    _m(
        CORE,
        "G1 el suscrito cierra también lo que no estaba abierto",
        "G1",
        '                    if state == "subscribed" and not tracker.is_open:\n',
        '                    if state == "subscribed" and False:\n',
    ),
    _m(
        CORE,
        "G1 el suscrito no llega al que entra",
        "G1",
        '        if state in ("connected", "subscribed"):\n',
        '        if state == "connected":\n',
    ),
    _m(
        CORE,
        "G1 el hueco del libro de 50 que sale se pierde",
        "G1",
        '        gap = instrument.gaps.pop("obu50").up(at)\n        if gap is not None:\n',
        '        gap = instrument.gaps.pop("obu50").up(at)\n'
        "        if gap is not None and False:\n",
    ),
    _m(
        CORE,
        "G1 el libro de 50 que sale no se acaba de cerrar",
        "G1",
        "        self._retired_books.append(_RetiredBook(spec, instrument.depth.pop(50), at))\n",
        "        instrument.depth.pop(50)\n",
    ),
    _m(
        CORE,
        "G1 una parada tras el cambio no explica el libro que salió",
        "G1",
        "            id(r): (r, r.cursors()) for r in (*self._retired, *self._retired_books)\n",
        "            id(r): (r, r.cursors()) for r in self._retired\n",
    ),
    _m(
        CORE,
        "G1 lo último de lo que sale es una anomalía",
        "G1",
        "            if left is not None and at - left < FAREWELL:\n",
        "            if left is not None and at - left < timedelta(0):\n",
    ),
    _m(
        CORE,
        "G1 lo de un instrumento que salió nunca es una anomalía",
        "G1",
        "            if left is not None and at - left < FAREWELL:\n",
        "            if left is not None:\n",
    ),
    _m(
        CORE,
        "G1 lo que llega de quien nunca estuvo no es una anomalía",
        "G1",
        "        for key in ((market, symbol, None), (market, symbol, level)):\n"
        "            left = self._left.get(key)\n",
        "        for key in ((market, symbol, None), (market, symbol, level)):\n"
        "            left = self._left.get(key, at)\n",
    ),
    _m(
        ADAPTER,
        "G1 el alimento del que entra no espera",
        "G1",
        "        self.feed.espera(nuevos)\n",
        "",
    ),
    _m(
        ADAPTER,
        "G1 el suscrito no llega al alimento",
        "G1",
        '        elif state == "subscribed":\n            self.feed.suscrito(market, at)\n',
        '        elif state == "subscribed":\n            pass\n',
    ),
    _m(
        ADAPTER,
        "G1 el que vuelve se juzga con los libros de antes",
        "G1",
        "            del self._books[book]\n",
        "            pass\n",
    ),
    _m(
        FEED,
        "G1 la cobertura del que entra empieza antes de su suscripción",
        "G1",
        "            self._suscrito[key] = at\n",
        "",
    ),
    _m(
        FEED,
        "G1 un corte olvida a los que esperan sin su conexión",
        "G1",
        "        self._esperan = {key for key in self._esperan if key[0] != market}\n",
        "",
    ),
    # G2, what the exchange has ends up being the last list
    _m(
        STREAM,
        "G2 lo que entra se pide antes de que salga lo demás",
        "G2",
        "        if leave:\n",
        "        if leave and all(s in confirmed for s in self._subscriptions):\n",
    ),
    _m(
        STREAM,
        "G2 lo que sale no se da de baja",
        "G2",
        '            return "UNSUBSCRIBE", leave\n',
        '            return "SUBSCRIBE", [s for s in self._subscriptions if s not in confirmed]\n',
    ),
    _m(
        STREAM,
        "G2 suscrito antes de la última respuesta",
        "G2",
        "            if self._settled or asked or self._pending(confirmed)[1]:\n",
        "            if self._settled or (asked and not self._connected):\n",
    ),
    _m(
        STREAM,
        "G2 suscrito con cada respuesta",
        "G2",
        "            if self._settled or asked or self._pending(confirmed)[1]:\n",
        "            if asked or self._pending(confirmed)[1]:\n",
    ),
    _m(
        STREAM,
        "G2 un cambio a la misma lista no dice nada",
        "G2",
        "                settle(self._wall.now())  # nothing to ask for: it had them already\n",
        "",
    ),
    _m(
        STREAM,
        "G2 un cambio durante otro se olvida",
        "G2",
        "        self._subscriptions = _checked(subscriptions, self._trade_type)\n"
        "        self._settled = False\n",
        "        if not self._settled and self._connected:\n            return\n"
        "        self._subscriptions = _checked(subscriptions, self._trade_type)\n"
        "        self._settled = False\n",
    ),
    _m(
        STREAM,
        "G2 una baja confirmada sigue contando",
        "G2",
        "                        del confirmed[subscription]\n",
        "                        self._settled = True\n",
    ),
    _m(
        STREAM,
        "G2 una petición rechazada se da por buena",
        "G2",
        '                if message.get("result") is not True:\n',
        '                if message.get("result") is None:\n',
    ),
    _m(
        STREAM,
        "G2 más de 100 temas",
        "G2",
        "    if len(result) > MAX_TOPICS_PER_CONNECTION:\n",
        "    if len(result) > MAX_TOPICS_PER_CONNECTION + 1:\n",
    ),
    # G3, the renewal of each connection
    _m(
        STREAM,
        "G3 la conexión no se renueva a su hora",
        "G3",
        "            if renews_at is not None and self._wall.now() >= renews_at:\n",
        "            if renews_at and self._wall.now() >= renews_at + timedelta(hours=1):\n",
    ),
    _m(
        STREAM,
        "G3 una sesión pasa de su límite",
        "G3",
        "    return at if at <= limit else at - timedelta(hours=1)\n",
        "    return at\n",
    ),
    _m(
        STREAM,
        "G3 una sesión se renueva una hora antes",
        "G3",
        "    return at if at <= limit else at - timedelta(hours=1)\n",
        "    return at - timedelta(hours=1)\n",
    ),
    _m(
        STREAM,
        "G3 la renovación espera como un fallo",
        "G3",
        "                planned = isinstance(exc, SessionRotation) and self._connected\n",
        "                planned = False\n",
    ),
    _m(
        STREAM,
        "G3 la renovación espera a que cierre la vieja",
        "G3",
        "                self._closing.add(task)\n",
        "                self._closing.add(task)\n                await task\n",
    ),
    _m(
        SERVICE,
        "G3 las dos conexiones se renuevan a la vez",
        "G3",
        'RENEWALS = {"SPOT": 37, "FUTURES": 52}\n',
        'RENEWALS = {"SPOT": 52, "FUTURES": 52}\n',
    ),
    _m(
        SERVICE,
        "G3 una renovación en punto",
        "G3",
        'RENEWALS = {"SPOT": 37, "FUTURES": 52}\n',
        'RENEWALS = {"SPOT": 37, "FUTURES": 0}\n',
    ),
    # G4, the settled rate in seconds
    _m(
        RATES,
        "G4 se pide en el mismo instante",
        "G4",
        "funding_time + FIRST)",
        "funding_time)",
    ),
    _m(
        RATES,
        "G4 se pide sin pausa",
        "G4",
        "            self._next[(symbol, funding_time)] = now + EVERY\n",
        "            self._next[(symbol, funding_time)] = now\n",
    ),
    _m(
        RATES,
        "G4 se pide una sola vez",
        "G4",
        "            self._next[(symbol, funding_time)] = now + EVERY\n",
        "            del self._next[(symbol, funding_time)]\n",
    ),
    _m(
        RATES,
        "G4 se sigue pidiendo la que ya llegó",
        "G4",
        "            del self._next[key]\n\n    def pedir(",
        "            pass\n\n    def pedir(",
    ),
    _m(
        RATES,
        "G4 un anuncio repetido vuelve a pedir la que ya llegó",
        "G4",
        "        if funding_time > self._last.get(symbol, datetime.min.replace("
        "tzinfo=funding_time.tzinfo)):\n",
        "        if funding_time:\n",
    ),
    _m(
        RATES,
        "G4 no se deja nunca",
        "G4",
        "if k[0] not in symbols or now >= k[1] + LIMIT]:\n",
        "if k[0] not in symbols]:\n",
    ),
    _m(
        RATES,
        "G4 se pide la de un contrato que ya no se graba",
        "G4",
        "if k[0] not in symbols or now >= k[1] + LIMIT]:\n",
        "if now >= k[1] + LIMIT]:\n",
    ),
    _m(
        RATES,
        "G4 todas en un paso",
        "G4",
        "if when <= now)[:most]\n",
        "if when <= now)\n",
    ),
    _m(
        SERVICE,
        "G4 el paso no tiene un máximo de tasas",
        "G4",
        "        for _ in range(SETTLED_PER_STEP):\n",
        "        for _ in known:\n",
    ),
    _m(
        SERVICE,
        "G4 una tasa hace esperar al paso por el presupuesto",
        "G4",
        "            if self._require_rest().limiter.room() < needed:\n",
        "            if self._require_rest().limiter.room() < 0:\n",
    ),
    _m(
        SERVICE,
        "G4 el presupuesto se mira una sola vez por paso",
        "G4",
        "        for _ in range(SETTLED_PER_STEP):\n"
        "            if self._require_rest().limiter.room() < needed:\n",
        "        for turn in range(SETTLED_PER_STEP):\n"
        "            if turn == 0 and self._require_rest().limiter.room() < needed:\n",
    ),
    _m(
        SERVICE,
        "G4 una tasa rechazada se repite sin mirar lo que es de las velas",
        "G4",
        "                attempts=1,\n",
        "",
    ),
    _m(
        SERVICE,
        "G4 las tasas gastan lo que es de las velas",
        "G4",
        "        needed = CANDLES_WEIGHT + ROUTES[",
        "        needed = ROUTES[",
    ),
    _m(
        BUDGET,
        "G4 un presupuesto bloqueado cuenta como libre",
        "G4",
        "            return 0.0\n",
        "            return self.capacity\n",
    ),
    _m(
        SERVICE,
        "G4 solo se piden las del universo",
        "G4",
        "        known = {s.symbol for s in futures}\n",
        "        known = {symbol for _, symbol in self._universe_keys}\n",
    ),
    _m(
        RATES,
        "G4 un anuncio nuevo olvida el de antes",
        "G4",
        "            self._next.setdefault(",
        "            self._next = {k: w for k, w in self._next.items() if k[0] != symbol}\n"
        "            self._next.setdefault(",
    ),
    _m(
        RATES,
        "G4 la que llega olvida también las siguientes",
        "G4",
        "if k[0] == symbol and k[1] <= funding_time]",
        "if k[0] == symbol]",
    ),
    _m(
        SERVICE,
        "G4 no se espera la del T_k anterior al arranque",
        "G4",
        "                    self._tasas.anunciada(row.symbol, before)\n",
        "                    pass\n",
    ),
    _m(
        SERVICE,
        "G4 lo que trae el barrido no cuenta como llegado",
        "G4",
        "            for row in rows:\n"
        "                self._tasas.llegada(row.symbol, row.funding_time)\n",
        "",
    ),
    _m(
        SERVICE,
        "G4 lo que llega no se guarda",
        "G4",
        "            if rows:\n"
        "                await self._db(self.sink.write_funding, rows)\n"
        "                self._tasas.llegada(symbol, moment)\n",
        "            if rows:\n                self._tasas.llegada(symbol, moment)\n",
    ),
]


def main(argv: list[str] | None = None) -> int:
    feed_tool.MUTANTS = MUTANTS
    feed_tool.FIXED = FIXED
    feed_tool.SEARCH = SEARCH
    feed_tool.RULES_R = RULES_G
    feed_tool.__doc__ = __doc__
    return feed_tool.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
