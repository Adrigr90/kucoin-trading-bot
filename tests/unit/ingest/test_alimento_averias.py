"""The fault model of the feed in the recorder (02 §7.3.9; F5-E3c): rows of every kind, the
frontiers of each market late or early, reconnections, altas (also while the recorder was
stopped) and bajas at any moment, batches that fail and are given again, and a previous run,
combined. Whatever the split into batches, what is written is what one selection at the end
gives over the coverage that the answers say (rules R1 to R6, as in ``test_alimento.py``)."""

from __future__ import annotations

import itertools
import os
from collections import Counter
from datetime import datetime, timedelta

from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

from kbot.ingest.alimento import (
    Alimento,
    Alta,
    Desconexion,
    Fila,
    Libro,
    Lote,
    Mark,
    Operacion,
    Prueba,
)
from tests.unit.ingest.alimento_comun import BTC, ETH, OUT, T0, UNIVERSO, XBT, at

SHRINK = os.environ.get("KBOT_SIM_SHRINK", "1") == "1"
SETTINGS = settings(
    max_examples=int(os.environ.get("KBOT_SIM_EXAMPLES", "300")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    phases=tuple(p for p in Phase if SHRINK or p not in (Phase.shrink, Phase.explain)),
)
KEYS = [BTC, ETH, XBT, OUT]
MARKETS = ["SPOT", "FUTURES"]
PREVIOUS = at(-40)
RING = timedelta(seconds=120)  # §7.3.3, written here again: the model never reads the code


def _second(moment: datetime) -> datetime:
    return moment.replace(microsecond=0)


def _selection(rows: list[Fila]) -> list[Fila]:
    """§7.3.2 written again for the model: the last valid book of each second by instrument
    and depth, the last proof of each second by connection, and every other row."""
    last: dict[tuple, int] = {}
    for i, row in enumerate(rows):
        if isinstance(row, Libro) and row.valido:
            last[("libro", row.market, row.symbol, row.depth, _second(row.recibido))] = i
        elif isinstance(row, Prueba):
            last[("prueba", row.market, _second(row.recibido))] = i
    chosen = set(last.values())
    return [
        row
        for i, row in enumerate(rows)
        if i in chosen or not (isinstance(row, Prueba) or (isinstance(row, Libro) and row.valido))
    ]


ROW = st.tuples(st.just("row"), st.sampled_from([BTC, BTC, XBT, XBT, ETH, OUT]), st.integers(0, 5))
LOTE = st.tuples(st.just("lote"), st.booleans())
ALTA = st.tuples(
    st.just("alta"),
    st.sampled_from([BTC, BTC, XBT, ETH, OUT]),
    st.integers(0, 9).map(lambda n: n == 0),
)
# several rows of one instrument and kind in a few milliseconds: one second with many books
BURST = st.tuples(
    st.just("burst"), st.sampled_from([BTC, XBT]), st.integers(1, 4), st.integers(2, 4)
)
# rows are most of a run, so that a second often has several of one instrument; altas and
# batches come often, so that what is selected is written
step = st.one_of(
    ROW,
    ROW,
    ROW,
    BURST,
    LOTE,
    LOTE,
    ALTA,
    st.tuples(st.just("proof"), st.sampled_from(MARKETS)),
    st.tuples(st.just("disc"), st.sampled_from(MARKETS)),
    st.tuples(st.just("front"), st.sampled_from([*MARKETS, "both", "both"])),
    st.tuples(st.just("wait"), st.integers(1, 1500)),
    st.tuples(st.just("pause"), st.integers(60, 200)),
    st.tuples(st.just("align")),
    st.tuples(st.just("reread")),
    st.tuples(st.just("baja"), st.integers(0, 8)),
    st.tuples(st.just("recon"), st.sampled_from(MARKETS)),
)


def _row(key: tuple[str, str], kind: int, now: datetime, seq: int) -> Fila:
    if kind == 5 and key[0] == "FUTURES":
        return Mark(key[1], str(seq), str(seq), now)
    if kind in (0, 5):
        return Operacion(*key, str(seq), str(seq), "1", "1", "buy", now)
    if kind == 4:
        return Libro(*key, 5, now, False, reason="secuencia")
    return Libro(*key, 50 if kind == 3 else 5, now, True, seq, now, (("1", "1"),), (("2", "1"),))


class Run:
    """One run of the model: what the feed was given, and what it wrote."""

    def __init__(self, restart: bool) -> None:
        self.restart = restart
        self.feed = Alimento(T0, marca=PREVIOUS if restart else None, ultimo_lote=3 * restart)
        self.feed.universo(UNIVERSO)
        self.now = at(-1.5)
        self.received: list[Fila] = []
        self.written: list[Lote] = []
        self.frontier: dict[str, datetime] = {}
        self.reconnected: dict[str, datetime] = dict.fromkeys(MARKETS, T0)
        self.built: dict[int, dict[str, datetime]] = {}  # the reconnections when built
        self.altas: list[Alta] = []
        self.lowered: set[int] = set()

    def reread(self) -> None:
        """What the service reads of the base each second: the altas without a written
        answer, and the bajas of those written open and not closed."""
        answers = {r.interest_id: r.kind for b in self.written for r in b.cobertura}
        self.feed.interes(
            [a for a in self.altas if a.interest_id not in answers],
            [i for i in self.lowered if answers.get(i) == "abierta"],
        )

    def give(self, row: Fila) -> None:
        self.feed.recibir(row)
        self.received.append(row)

    def batch(self, ok: bool) -> None:
        lote = self.feed.lote()
        if lote is None:
            return
        self.built.setdefault(lote.batch_id, dict(self.reconnected))
        fronts = list(self.frontier.values())
        sealed = len(fronts) == len(MARKETS) and lote.hasta <= min(fronts)
        assert lote.hasta == T0 or sealed, f"R1 | the mark {lote.hasta} passes {self.frontier}"
        if ok:
            self.feed.escrito(lote)
            self.written.append(lote)

    def play(self, steps: list[tuple]) -> None:
        hold = False  # after an alignment, the time stays until a step that is not a frontier
        for seq, item in enumerate(steps, 1):
            if item[0] != "front":
                if not hold:
                    self.now += timedelta(milliseconds=41)
                hold = False
            match item:
                case ("row", key, kind):
                    self.give(_row(key, kind, self.now, seq))
                case ("burst", key, kind, n):
                    for i in range(n):
                        self.now += timedelta(milliseconds=3)
                        self.give(_row(key, kind, self.now, seq * 10 + i))
                case ("proof", market):
                    self.give(Prueba(market, self.now))
                case ("disc", market):
                    self.give(
                        Desconexion(
                            market, self.now - timedelta(seconds=3), self.now, "desconexion"
                        )
                    )
                case ("front", which):
                    for market in MARKETS if which == "both" else [which]:
                        self.feed.frontera(market, self.now)
                        self.frontier[market] = self.now
                case ("wait", ms):
                    self.now += timedelta(milliseconds=ms)
                case ("pause", s):
                    self.now += timedelta(seconds=s)
                case ("reread",):
                    self.reread()
                case ("align",):  # the next whole second: a row at a mark
                    self.now = self.now.replace(microsecond=0) + timedelta(seconds=1)
                    hold = True
                case ("alta", key, stopped):
                    one = Alta(len(self.altas) + 1, *key, at(-5) if stopped else self.now)
                    self.altas.append(one)
                    self.feed.interes([one], [])
                case ("baja", i) if i < len(self.altas):
                    self.lowered.add(self.altas[i].interest_id)
                    self.feed.interes([], [self.altas[i].interest_id])
                case ("recon", market):
                    self.feed.reconexion(market, self.now)
                    self.reconnected[market] = self.now
                case ("lote", ok):
                    self.batch(ok)
        self.now += timedelta(seconds=1)
        for market in MARKETS:
            self.feed.frontera(market, self.now)
            self.frontier[market] = self.now
        for _ in range(3):
            self.batch(True)
        assert self.feed.lote() is None, "R6 | a batch after everything was written"


def _check(run: Run) -> None:
    written = run.written
    assert written, "R6 | the end writes no batch"
    first = 4 if run.restart else 1
    ids = [b.batch_id for b in written]
    assert ids == list(range(first, first + len(written))), f"R6 | the batches {ids}"
    lost = (PREVIOUS, T0) if run.restart else None
    assert written[0].lost == lost, f"R6 | the lost interval {written[0].lost}"
    assert all(b.lost is None for b in written[1:]), "R6 | the lost interval twice"
    for before, after in itertools.pairwise(written):
        assert after.previous == before.batch_id, "R6 | the previous batch"
        assert before.hasta <= after.hasta, "R1 | the mark goes back"
    final = written[-1].hasta
    for b in written:
        assert b.hasta == b.hasta.replace(microsecond=0), f"R1 | the mark {b.hasta}"
        late = [r for r in b.filas() if r.recibido >= b.hasta]
        assert not late, f"R1 | rows at or after the mark {b.hasta}: {late[:2]}"
    pool = [r for r in run.received if T0 <= r.recibido < final]
    chosen = _selection(pool)
    spans = _coverage(run, chosen)

    def covered(row: Fila) -> bool:
        if isinstance(row, Prueba | Desconexion):
            return True
        return any(a <= row.recibido < b for a, b in spans.get((row.market, row.symbol), []))

    got = Counter(r for b in written for r in b.filas())
    twice = [r for r, n in got.items() if n > 1]
    assert not twice, f"R5 | written twice: {twice[:2]}"
    outside = [r for r in got if not covered(r)]
    assert not outside, f"R3 | written out of its coverage: {outside[:2]}"
    expected = Counter(r for r in chosen if covered(r))
    missing = list((expected - got).elements())
    extra = list((got - expected).elements())
    assert not missing and not extra, f"R2 | missing {missing[:2]}, extra {extra[:2]}"


def _coverage(run: Run, chosen: list[Fila]) -> dict[tuple[str, str], list[list[datetime]]]:
    """The coverage of each instrument from the answers written, each answer checked."""
    final = run.written[-1].hasta
    holders: dict[tuple[str, str], set[int]] = {}
    spans: dict[tuple[str, str], list[list[datetime]]] = {}
    answered: Counter[int] = Counter()
    recorded = {a.interest_id: a.recorded_at for a in run.altas}
    for b in run.written:
        for r in b.cobertura:
            key = (r.market, r.symbol)
            if r.kind == "cerrada":
                assert r.hasta == b.hasta, f"R5 | closed at {r.hasta}, its batch at {b.hasta}"
                holders[key].discard(r.interest_id)
                if not holders[key]:
                    spans[key][-1][1] = b.hasta
                continue
            answered[r.interest_id] += 1
            if recorded[r.interest_id] < T0:
                assert r.cause == "grabador_parado", f"R4 | an alta while stopped: {r}"
                continue
            assert r.cause != "grabador_parado", f"R4 | stopped, and it was not: {r}"
            if holders.get(key):
                assert r.kind == "abierta", f"R4 | {r} of an instrument covered"
                assert r.desde == spans[key][-1][0], f"R4 | {r} of a coverage that began before"
                holders[key].add(r.interest_id)
                continue
            floor = max(T0, run.built[b.batch_id][key[0]], b.hasta - RING)
            if spans.get(key):
                floor = max(floor, spans[key][-1][1])
            ring = [
                x.recibido
                for x in chosen
                if isinstance(x, Operacion | Mark | Libro)
                and (x.market, x.symbol) == key
                and floor <= x.recibido < b.hasta
            ]
            if key == OUT or not ring:
                assert r.kind == "imposible", f"R4 | {r} with nothing in its ring"
                assert r.cause == "sin_datos_validos", f"R4 | {r}"
                continue
            assert r == type(r)(r.interest_id, *key, "abierta", desde=min(ring)), f"R4 | {r}"
            holders[key] = {r.interest_id}
            spans.setdefault(key, []).append([min(ring), final])
    assert all(n == 1 for n in answered.values()), f"R4 | answers {answered}"
    unanswered = {a.interest_id for a in run.altas} - set(answered)
    assert not unanswered, f"R4 | altas without an answer {unanswered}"
    kinds = Counter((r.interest_id, r.kind) for b in run.written for r in b.cobertura)
    open_ = {i for i in run.lowered if kinds[(i, "abierta")] and not kinds[(i, "cerrada")]}
    assert not open_, f"R5 | lowered and never closed {open_}"
    return spans


@SETTINGS
@given(st.lists(step, min_size=30, max_size=160), st.booleans())
def test_the_fault_model_any_split_gives_one_selection_at_the_end(
    steps: list[tuple], restart: bool
) -> None:
    run = Run(restart)
    run.play(steps)
    _check(run)
