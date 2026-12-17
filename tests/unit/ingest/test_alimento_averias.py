"""The fault model of the feed in the recorder (02 §7.3.9; F5-E3c): rows of every kind, the
frontiers of each market late or early, reconnections, altas (also while the recorder was
stopped) and bajas at any moment, batches that fail and are given again, and a previous run,
combined. Whatever the split into batches, what is written is what one selection at the end
gives over the coverage that the answers say (rules R1 to R6, as in ``test_alimento.py``)."""

from __future__ import annotations

import itertools
import os
import pickle
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta

from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

from kbot.ingest.alimento import (
    Alimento,
    AlimentoError,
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
WRITTEN = Desconexion("SPOT", at(-50), at(-45), "desconexion")  # by the run before
PRIOR = Lote(3, 2, PREVIOUS, None, (), (), (), (), (WRITTEN,), (), "0" * 64)  # its batch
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


def _clash(row: Fila) -> Fila | None:
    """Another row with the key of ``row`` in its table of 0008: a different observation."""
    if isinstance(row, Operacion):
        return replace(row, price=row.price + "1")
    if isinstance(row, Mark):
        return replace(row, value=row.value + "1")
    if isinstance(row, Libro) and row.valido:
        return Libro(row.market, row.symbol, row.depth, row.recibido, False, reason="secuencia")
    if isinstance(row, Libro):
        return Libro(row.market, row.symbol, row.depth, row.recibido, True, 1, row.recibido, (), ())
    if isinstance(row, Desconexion):
        return replace(row, cause="sin_pong" if row.cause != "sin_pong" else "desconexion")
    return None


def _keys(written: list[Lote]) -> list[str]:
    """The keys of the six tables of 0008 over every batch written: what repeats."""
    keys: Counter[tuple[object, ...]] = Counter()
    for b in written:
        for r in b.operaciones:
            keys[("feed_trades", r.market, r.symbol, r.sequence, r.recibido)] += 1
        for r in b.marks:
            keys[("feed_marks", r.symbol, r.kucoin_time, r.recibido)] += 1
        for r in b.libros:
            s = _second(r.recibido)
            keys[("feed_books", r.market, r.symbol, r.depth, s, r.recibido)] += 1
            if r.valido:
                keys[("feed_books valid", r.market, r.symbol, r.depth, s)] += 1
        for r in b.pruebas:
            keys[("feed_proofs", r.market, _second(r.recibido))] += 1
        for r in b.desconexiones:
            keys[("feed_disconnections", r.market, r.started_at)] += 1
        for r in b.cobertura:
            keys[("feed_coverage", r.interest_id, r.kind)] += 1
    return [str(k) for k, n in keys.items() if n > 1]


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
    st.tuples(st.just("disc"), st.sampled_from(MARKETS), st.sampled_from([3, 3, 60])),
    st.tuples(st.just("front"), st.sampled_from([*MARKETS, "both", "both"])),
    st.tuples(st.just("wait"), st.integers(1, 1500)),
    st.tuples(st.just("pause"), st.integers(60, 200)),
    st.tuples(st.just("align")),
    st.tuples(st.just("reread")),
    st.tuples(st.just("baja"), st.integers(0, 8)),
    st.tuples(st.just("recon"), st.sampled_from(MARKETS)),
    st.tuples(st.just("again")),
    st.tuples(st.just("clash")),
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
        # the run before wrote a disconnection of Spot: a new one starts after it, also
        # before that run's mark (residual of F5E3C-02)
        before = [WRITTEN] if restart else []
        self.feed = Alimento(
            T0,
            marca=PREVIOUS if restart else None,
            ultimo_lote=3 * restart,
            desconexiones=before,
        )
        self.last_disc: dict[str, datetime] = {d.market: d.started_at for d in before}
        self.feed.universo(UNIVERSO)
        self.now = at(-1.5)
        self.received: list[Fila] = []
        self.written: list[Lote] = []
        self.frontier: dict[str, datetime] = {}
        self.reconnected: dict[str, datetime] = dict.fromkeys(MARKETS, T0)
        self.built: dict[int, dict[str, datetime]] = {}  # the reconnections when built
        self.altas: list[Alta] = []
        self.lowered: set[int] = set()
        self.last: Fila | None = None  # the last row given, to give again or to clash with

    def reread(self) -> None:
        """What the service reads of the base each second: the altas without a written
        answer, and the bajas of those written open and not closed."""
        answers = {r.interest_id: r.kind for b in self.written for r in b.cobertura}
        self.feed.interes(
            [a for a in self.altas if a.interest_id not in answers],
            [i for i in self.lowered if answers.get(i) == "abierta"],
        )

    def give(self, row: Fila) -> None:
        """A row the model takes as valid: one from before the start leaves the feed as
        it was (R1), and a refusal fails with its rule, never as an error of its own
        (F5E3C2-16)."""
        before = pickle.dumps(self.feed) if row.recibido < T0 else None
        try:
            self.feed.recibir(row)
        except AlimentoError as error:
            rule = "R2" if isinstance(row, Desconexion) else "R1"
            raise AssertionError(f"{rule} | a valid row refused: {row}: {error}") from None
        if before is not None:
            assert pickle.dumps(self.feed) == before, f"R1 | kept from before the start: {row}"
        self.received.append(row)
        self.last = row

    def again(self, row: Fila, same: bool) -> None:
        """The last row given again (``same``), or another with its key in the base: the
        same row is taken once, another is refused (F5E3C-02); behind a frontier, both are
        refused, and before the start nothing is kept."""
        behind = row.market in self.frontier and row.recibido < self.frontier[row.market]
        if row.recibido < T0 or (same and not behind):
            try:
                self.feed.recibir(row)  # nothing kept, or the checks find it written once
            except AlimentoError as error:
                rule = "R1" if row.recibido < T0 else "R2"
                raise AssertionError(f"{rule} | refused again: {row}: {error}") from None
            return
        try:
            self.feed.recibir(row)
        except AlimentoError:
            return
        raise AssertionError(f"R2 | taken: {row}, with the key of {self.last}")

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
                case ("disc", market, back):  # back 60: a stopped process, before the mark
                    row = Desconexion(
                        market, self.now - timedelta(seconds=back), self.now, "desconexion"
                    )
                    last = self.last_disc.get(market)
                    if row.recibido >= T0 and last is not None and row.started_at <= last:
                        self.again(row, same=False)  # its start is not after the last one
                    else:
                        self.give(row)
                        if row.recibido >= T0:
                            self.last_disc[market] = row.started_at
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
                case ("again",) if self.last is not None:
                    self.again(self.last, same=True)
                case ("clash",) if self.last is not None and _clash(self.last) is not None:
                    self.again(_clash(self.last), same=False)  # type: ignore[arg-type]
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

    repeated = _keys([*written, *([PRIOR] if run.restart else [])])
    assert not repeated, f"R2 | a key of the base twice: {repeated[:2]}"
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
                assert key in holders, f"R4 | {r} closes a coverage never opened"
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
            assert r == type(r)(r.interest_id, *key, "abierta", desde=min(ring), l50=False), (
                f"R4 | {r}"
            )
            holders[key] = {r.interest_id}
            spans.setdefault(key, []).append([min(ring), final])
    assert all(n == 1 for n in answered.values()), f"R4 | answers {answered}"
    unanswered = {a.interest_id for a in run.altas} - set(answered)
    assert not unanswered, f"R4 | altas without an answer {unanswered}"
    kinds = Counter((r.interest_id, r.kind) for b in run.written for r in b.cobertura)
    open_ = {i for i in run.lowered if kinds[(i, "abierta")] and not kinds[(i, "cerrada")]}
    assert not open_, f"R5 | lowered and never closed {open_}"
    return spans


def test_r1_a_disconnection_before_the_start_leaves_nothing_for_the_next_one() -> None:
    """F5E3C2-16: the first disconnection, received before the start, is ignored; the
    second, received after it with an earlier start, is the first of the run and is
    taken. Feeding the first one breaks R1 at once, not as a refusal of the second."""
    run = Run(restart=False)
    run.now = at(-0.541)
    # received at -0.5 s and started at -1.5 s; then received at +0.1 s, started at -2 s
    run.play([("disc", "SPOT", 1), ("wait", 518), ("disc", "SPOT", 2.1)])
    assert [r.started_at for r in run.received] == [at(-1.5), at(-2)]
    _check(run)


@SETTINGS
@given(st.lists(step, min_size=30, max_size=160), st.booleans())
def test_the_fault_model_any_split_gives_one_selection_at_the_end(
    steps: list[tuple], restart: bool
) -> None:
    run = Run(restart)
    run.play(steps)
    _check(run)
