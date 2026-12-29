"""The feed of the simulator in the recorder (02 §7.3.2 to §7.3.4; F5-E3c), without I/O.

The core of the recorder hands each row it would record here, in the order of its queue, and
the service puts a frontier of each market in that queue each time it reads it: everything
received before the frontier is ahead of it (§7.3.4). A second ``[S, S+1)`` is sealed once
the frontiers of every market reach ``S + 1``; only then are its last valid book (by
instrument and depth) and its last proof (by connection) chosen, and they never change.

Each batch carries:

- its mark ``hasta``, the end of the last sealed second, never ahead of a frontier;
- every row received before it and not yet written: the trades, the marks, the invalid books
  and the disconnections, all of them; the valid books and the proofs, those chosen;
- the answers of the coverage of that batch, with the rows of the ring each new one brings
  (§7.3.3), and the closing of the coverage of each alta lowered, at its mark.

Only the rows of an instrument covered go into a batch; the proofs and the disconnections are
of the connection, and always do. The ring keeps, for each instrument of the universe or
covered, the last 120 s of what would be recorded of it, with the same selection.

A batch not acknowledged is given again, the same, and no later one is made before (§7.3.4).
Nothing here reads a clock: every instant comes from the caller.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache

from kbot.market.timeutil import as_utc, floor_to

MARKETS = ("SPOT", "FUTURES")
SEGUNDO = timedelta(seconds=1)
ORDEN_MAX = 32_767  # int2 in 0008
ANILLO = timedelta(seconds=120)  # §7.3.3: what an alta finds already recorded

DEPTHS = (5, 50)
CAUSAS = frozenset(
    {
        "desconexion",
        "rotacion_planificada",
        "sin_pong",
        "suscripcion_rechazada",
        "proceso_detenido",
        "mensaje_invalido",
    }
)
# whole, and without leading zeros (one text per number, F5E3C2-15): PostgreSQL's ``$`` is
# the end, Python's is not
_DIGITS = re.compile(r"0|[1-9][0-9]*")
_TIME = re.compile(r"0|[1-9][0-9]{0,29}")  # a trade's time: a number for ``adelantada``
_NUMBER = re.compile(r"[0-9]")  # its start
INT8_MAX = 2**63 - 1  # int8: the sequence of a book, an alta, a batch
INT4_MAX = 2**31 - 1  # int4: the counts of a batch

Nivel = tuple[str, str]  # [price, size] in KuCoin's text


class AlimentoError(ValueError):
    """A row or an instant that the feed cannot take: a caller's error, never data."""


def _require(ok: bool, what: str) -> None:
    """The checks of migration 0008 and what PostgreSQL can hold: a row the base would refuse
    never enters a batch, since a refused batch is retried with the same content and the feed
    would stop (§7.3.4; F5E3C-01)."""
    if not ok:
        raise AlimentoError(what)


def _text(value: object, what: str) -> str:
    """Text a column can hold: a ``str`` in UTF-8 and without NUL."""
    if not isinstance(value, str):
        raise AlimentoError(f"{what} is text")
    _require("\x00" not in value, f"{what} has no NUL")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise AlimentoError(f"{what} is UTF-8") from None
    return value


def _digits(value: object, what: str) -> str:
    _require(_DIGITS.fullmatch(_text(value, what)) is not None, f"{what} in digits")
    return value  # type: ignore[return-value]


def _time(value: object, what: str) -> str:
    _require(_TIME.fullmatch(_text(value, what)) is not None, f"{what} in at most 30 digits")
    return value  # type: ignore[return-value]


def _amount(value: object, what: str) -> str:
    _require(_NUMBER.match(_text(value, what)) is not None, f"{what} starts with a digit")
    return value  # type: ignore[return-value]


def _one_of(value: object, allowed: Iterable[str], what: str) -> None:
    _require(isinstance(value, str) and value in allowed, f"{what}: {value!r}")


def _integer(value: object, low: int, high: int, what: str) -> None:
    ok = isinstance(value, int) and not isinstance(value, bool)
    _require(ok and low <= value <= high, f"{what}: {value!r}")  # type: ignore[operator]


def _moment(value: object, what: str) -> datetime:
    """An aware instant, in UTC: the same instant is the same row (F5E3C-02)."""
    try:
        return as_utc(value, what)  # type: ignore[arg-type]
    except (TypeError, ValueError) as error:
        raise AlimentoError(str(error)) from None


@lru_cache(maxsize=1 << 16)
def _is_amount(value: str) -> bool:
    """Whether ``_amount`` takes a text. A book repeats most of the levels of the one before it,
    up to ten times a second, so each text is looked at once."""
    try:
        _amount(value, "")
    except AlimentoError:
        return False
    return True


def _niveles(value: object, what: str) -> tuple[Nivel, ...] | None:
    """The levels of a book, copied into tuples: what a hash names never changes after it
    (F5E3C-03)."""
    if value is None:
        return None
    _require(isinstance(value, tuple | list), f"{what} are a list of levels")
    levels: list[Nivel] = []
    for level in value:  # type: ignore[attr-defined]
        if not (isinstance(level, tuple | list) and len(level) == 2):
            raise AlimentoError(f"{what}: [price, size]")
        for text, name in zip(level, ("price", "size"), strict=True):
            if not (isinstance(text, str) and _is_amount(text)):
                _amount(text, f"{what}: a {name}")
        levels.append((level[0], level[1]))
    return tuple(levels)


def _fija(row: object, name: str, value: object) -> None:
    object.__setattr__(row, name, value)  # a frozen row, normalized once when built


@dataclass(frozen=True, slots=True)
class Operacion:
    """A row of ``market.feed_trades``."""

    market: str
    symbol: str
    kucoin_time: str
    sequence: str
    price: str
    size: str
    side: str
    recibido: datetime
    orden: int = 0  # its place among the rows of its key read at the same reading (R7)

    def __post_init__(self) -> None:
        _one_of(self.market, MARKETS, "a trade of an unknown market")
        _text(self.symbol, "the symbol of a trade")
        _time(self.kucoin_time, "the time of a trade")
        _digits(self.sequence, "the sequence of a trade")
        _amount(self.price, "the price of a trade")
        _amount(self.size, "the size of a trade")
        _one_of(self.side, ("buy", "sell"), "a trade of side")
        _fija(self, "recibido", _moment(self.recibido, "recibido"))
        _integer(self.orden, 0, ORDEN_MAX, "the order of a row in its reading")


@dataclass(frozen=True, slots=True)
class Mark:
    """A row of ``market.feed_marks`` (Futures only)."""

    symbol: str
    kucoin_time: str
    value: str
    recibido: datetime
    orden: int = 0  # its place among the rows of its key read at the same reading (R7)
    hora_ns: str | None = None  # its time whole, where it is in ns; ``kucoin_time`` is in ms

    def __post_init__(self) -> None:
        _text(self.symbol, "the symbol of a mark")
        _digits(self.kucoin_time, "the time of a mark")
        if self.hora_ns is not None:
            _digits(self.hora_ns, "the time in ns of a mark")
            same = int(self.hora_ns) // 1_000_000 == int(self.kucoin_time)
            _require(same, "the two times of a mark are not the same one")
        _amount(self.value, "the value of a mark")
        _fija(self, "recibido", _moment(self.recibido, "recibido"))
        _integer(self.orden, 0, ORDEN_MAX, "the order of a row in its reading")

    @property
    def market(self) -> str:
        return "FUTURES"


@dataclass(frozen=True, slots=True)
class Libro:
    """A row of ``market.feed_books``: a valid book with its levels, an invalid one with its
    reason and without levels (F5E3-01). The levels are kept as tuples of text."""

    market: str
    symbol: str
    depth: int
    recibido: datetime
    valido: bool
    sequence: int | None = None
    published_at: datetime | None = None
    bids: tuple[Nivel, ...] | None = None
    asks: tuple[Nivel, ...] | None = None
    reason: str | None = None
    orden: int = 0  # its place among the rows of its key read at the same reading (R7)

    def __post_init__(self) -> None:
        _one_of(self.market, MARKETS, "a book of an unknown market")
        _text(self.symbol, "the symbol of a book")
        ok = isinstance(self.depth, int) and not isinstance(self.depth, bool)
        _require(ok and self.depth in DEPTHS, f"a book of depth {self.depth!r}")
        _fija(self, "recibido", _moment(self.recibido, "recibido"))
        _require(isinstance(self.valido, bool), "a book is valid or not")
        _integer(self.orden, 0, ORDEN_MAX, "the order of a row in its reading")
        if self.sequence is not None:
            _integer(self.sequence, 0, INT8_MAX, "the sequence of a book")
        if self.published_at is not None:
            _fija(self, "published_at", _moment(self.published_at, "published_at"))
        _fija(self, "bids", _niveles(self.bids, "the bids"))
        _fija(self, "asks", _niveles(self.asks, "the asks"))
        if self.reason is not None:
            _text(self.reason, "the reason of a book")
        complete = None not in (self.sequence, self.published_at, self.bids, self.asks)
        if self.valido and not (complete and self.reason is None):
            raise AlimentoError("a valid book has its sequence, its time and its levels")
        if not self.valido and (self.bids is not None or self.asks is not None or not self.reason):
            raise AlimentoError("an invalid book has its reason and no levels")


@dataclass(frozen=True, slots=True)
class Prueba:
    """A proof of life of a connection: any message or pong received (§7.3.5)."""

    market: str
    recibido: datetime

    def __post_init__(self) -> None:
        _one_of(self.market, MARKETS, "a proof of an unknown market")
        _fija(self, "recibido", _moment(self.recibido, "recibido"))


@dataclass(frozen=True, slots=True)
class Desconexion:
    """A disconnection, written once detected (§7.3.5). Its key in the base is its market
    and its start, the last proof of life before it: one start, one disconnection."""

    market: str
    started_at: datetime
    recibido: datetime
    cause: str

    def __post_init__(self) -> None:
        _one_of(self.market, MARKETS, "a disconnection of an unknown market")
        _fija(self, "started_at", _moment(self.started_at, "started_at"))
        _fija(self, "recibido", _moment(self.recibido, "recibido"))
        _one_of(self.cause, CAUSAS, "a disconnection of cause")
        _require(self.started_at <= self.recibido, "a disconnection detected before it began")


Fila = Operacion | Mark | Libro | Prueba | Desconexion
DeInstrumento = Operacion | Mark | Libro


@dataclass(frozen=True, slots=True)
class Alta:
    """An alta of ``market.feed_interest``, as the recorder reads it."""

    interest_id: int
    market: str
    symbol: str
    recorded_at: datetime

    def __post_init__(self) -> None:
        _integer(self.interest_id, -INT8_MAX - 1, INT8_MAX, "the interest_id of an alta")
        _one_of(self.market, MARKETS, "an alta of an unknown market")
        _text(self.symbol, "the symbol of an alta")
        _fija(self, "recorded_at", _moment(self.recorded_at, "recorded_at"))


@dataclass(frozen=True, slots=True)
class Respuesta:
    """A row of ``market.feed_coverage``."""

    interest_id: int
    market: str
    symbol: str
    kind: str  # abierta, imposible or cerrada
    desde: datetime | None = None
    hasta: datetime | None = None
    cause: str | None = None
    # abierta only: whether it promises depth 50, the instrument's when it opens (F5E3C2-01)
    l50: bool | None = None


@dataclass(frozen=True, slots=True)
class Lote:
    """A batch: its rows, in the order they are written, and its row of ``feed_batches``."""

    batch_id: int
    previous: int | None
    hasta: datetime
    lost: tuple[datetime, datetime] | None
    operaciones: tuple[Operacion, ...]
    marks: tuple[Mark, ...]
    libros: tuple[Libro, ...]
    pruebas: tuple[Prueba, ...]
    desconexiones: tuple[Desconexion, ...]
    cobertura: tuple[Respuesta, ...]
    sha256: str

    def filas(self) -> tuple[Fila, ...]:
        return (*self.operaciones, *self.marks, *self.libros, *self.pruebas, *self.desconexiones)


def _second(moment: datetime) -> datetime:
    return floor_to(moment, SEGUNDO)


def _clave(fila: Fila) -> tuple[object, ...] | None:
    """The key of a row in its table of 0008, while it is not sealed: a trade, a mark, a book
    (its ``segundo`` comes from ``recibido``). A proof is one per second by the selection, and
    a disconnection is keyed by its start (``Alimento.recibir``)."""
    if isinstance(fila, Operacion):
        return ("operacion", fila.market, fila.symbol, fila.sequence, fila.recibido, fila.orden)
    if isinstance(fila, Mark):
        return ("mark", fila.symbol, fila.kucoin_time, fila.recibido, fila.orden)
    if isinstance(fila, Libro):
        return ("libro", fila.market, fila.symbol, fila.depth, fila.recibido, fila.orden)
    return None


def _instrumento(fila: DeInstrumento) -> tuple[str, str]:
    return fila.market, fila.symbol


def _plain(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, tuple | list):
        return [_plain(v) for v in value]
    return value


def huella(lote_sin_huella: dict[str, object]) -> str:
    """The sha256 of the canonical content of a batch: every row, in its order, as JSON."""
    text = json.dumps(_plain_tree(lote_sin_huella), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonica(fila: Fila | Respuesta) -> dict[str, object]:
    """A row as its batch's hash takes it: what KuCoin does not give is not in it (KR11)."""
    row = asdict(fila)
    if row.get("hora_ns", "") is None:
        del row["hora_ns"]
    return row


def _plain_tree(value: object) -> object:
    if isinstance(value, dict):
        return {k: _plain_tree(v) for k, v in value.items()}
    if isinstance(value, tuple | list):
        return [_plain_tree(v) for v in value]
    return _plain(value)


def seleccion(filas: Iterable[Fila]) -> list[Fila]:
    """The selection of §7.3.2 over rows of sealed seconds, in their order: every trade, mark,
    invalid book and disconnection; the last valid book of each second by instrument and
    depth; the last proof of each second by connection (F5E3-01). Deterministic: it depends
    only on the rows and their order."""
    rows = list(filas)
    last_book: dict[tuple[str, str, int, datetime], int] = {}
    last_proof: dict[tuple[str, datetime], int] = {}
    for i, row in enumerate(rows):
        if isinstance(row, Libro) and row.valido:
            last_book[(row.market, row.symbol, row.depth, _second(row.recibido))] = i
        elif isinstance(row, Prueba):
            last_proof[(row.market, _second(row.recibido))] = i
    keep = set(last_book.values()) | set(last_proof.values())
    return [
        row
        for i, row in enumerate(rows)
        if not ((isinstance(row, Libro) and row.valido) or isinstance(row, Prueba)) or i in keep
    ]


@dataclass
class _Cubierto:
    desde: datetime  # the start of its current continuous recording
    altas: set[int] = field(default_factory=set)


class Alimento:
    """The feed of one run of the recorder.

    ``arranque`` is a whole second, the first one it records: what was received before is
    not recorded, and after a previous run (``marca``, its last batch) the batch says the
    interval between them is lost. ``respondidas`` are the altas already answered, and
    ``abiertas`` those answered abierta without their close: they stay covered from the start,
    and the lost interval is their gap (§7.3.6); ``prometen`` are those of them that promise
    depth 50 (F5E3C2-01). ``desconexiones`` are the last disconnection written of each
    market: a new one starts after it, whatever the marks (F5E3C-02).
    """

    def __init__(
        self,
        arranque: datetime,
        ultimo_lote: int = 0,
        marca: datetime | None = None,
        respondidas: Iterable[int] = (),
        abiertas: Iterable[Alta] = (),
        desconexiones: Iterable[Desconexion] = (),
        markets: tuple[str, ...] = MARKETS,
        prometen: Iterable[int] = (),
    ) -> None:
        arranque = _moment(arranque, "arranque")
        if arranque != _second(arranque):
            raise AlimentoError("the start of the feed is a whole second")
        if marca is not None:
            marca = _moment(marca, "marca")
            _require(marca == _second(marca), "the last mark written is a whole second")
            _require(marca <= arranque, "the last mark written is not after the start")
        _integer(ultimo_lote, 0, INT8_MAX, "the last batch written")
        _require(all(m in MARKETS for m in markets), f"the markets {markets!r}")
        self.arranque = arranque
        self._markets = markets
        self._frontera: dict[str, datetime] = {}
        self._reconexion: dict[str, datetime] = dict.fromkeys(markets, arranque)
        self._esperan: set[tuple[str, str]] = set()  # without their subscription yet
        self._suscrito: dict[tuple[str, str], datetime] = {}
        self._sin_sellar: list[Fila] = []
        self._claves: dict[tuple[object, ...], Fila] = {}  # those of the rows not sealed
        self._desconexion: dict[str, Desconexion] = {}  # the last one of each market
        for written in desconexiones:
            _require(isinstance(written, Desconexion), "a disconnection written")
            _require(written.market not in self._desconexion, "one last disconnection a market")
            self._desconexion[written.market] = written
        self._sellado = arranque  # every row received before it is selected
        self._anillo: dict[tuple[str, str], deque[DeInstrumento]] = {}
        self._universo: set[tuple[str, str]] = set()
        self._l50: set[tuple[str, str]] = set()  # the instruments recorded with depth 50
        self._prometen: set[int] = set(prometen)  # open altas that promise depth 50
        self._cubiertos: dict[tuple[str, str], _Cubierto] = {}
        self._altas: dict[int, Alta] = {}  # open altas, answered abierta
        self._escrito: dict[tuple[str, str], datetime] = {}  # where a closed coverage ended
        self._respondidas: set[int] = set(respondidas)
        self._nuevas: list[Alta] = []
        self._bajas: list[int] = []  # altas lowered, to close
        self._listas: list[Fila] = []
        self._ultimo = ultimo_lote
        self._marca = marca
        self._perdido = (marca, arranque) if marca is not None and marca < arranque else None
        self._pendiente: Lote | None = None
        for alta in abiertas:
            key = (alta.market, alta.symbol)
            self._cubiertos.setdefault(key, _Cubierto(desde=arranque)).altas.add(alta.interest_id)
            self._altas[alta.interest_id] = alta
            self._respondidas.add(alta.interest_id)

    # -- what comes in -----------------------------------------------------------------------

    def universo(
        self, instrumentos: Iterable[tuple[str, str]], l50: Iterable[tuple[str, str]] = ()
    ) -> None:
        """The instruments the recorder records, and those of them with depth 50: an alta
        answered abierta promises the depth its instrument has then (F5E3C2-01)."""
        self._universo = set(instrumentos)
        self._l50 = set(l50)
        for key in list(self._anillo):
            if key not in self._universo and key not in self._cubiertos:
                del self._anillo[key]

    def recibir(self, fila: Fila) -> None:
        """A row, in the order of the queue. One received before the start is not recorded;
        one received before a frontier its market already passed is a caller's error.

        Its key in the base is its identity (F5E3C-02): the same row again is taken once,
        and a different one with the key of another is a caller's error, never dropped. A
        disconnection starts after the last one of its market, also the last written by a
        run before (``desconexiones``): its start is its key, and may be before any mark."""
        _require(isinstance(fila, Fila), "a row of the feed")
        if fila.market not in self._markets:
            raise AlimentoError(f"a row of an unknown market: {fila.market}")
        if fila.recibido < self.arranque:
            return
        frontier = self._frontera.get(fila.market)
        if frontier is not None and fila.recibido < frontier:
            raise AlimentoError("a row received before a frontier of its market came after it")
        if isinstance(fila, Desconexion):
            last = self._desconexion.get(fila.market)
            if last is not None and fila.started_at <= last.started_at:
                if fila != last:
                    raise AlimentoError("a disconnection starts after the last of its market")
                return  # the same row again
            self._desconexion[fila.market] = fila
        key = _clave(fila)
        if key is not None:
            seen = self._claves.get(key)
            if seen is not None:
                if seen != fila:
                    raise AlimentoError(
                        f"two different rows with the same key of its table: {key[:3]}"
                    )
                return  # the same row again
            self._claves[key] = fila
        self._sin_sellar.append(fila)

    @property
    def cubiertos(self) -> frozenset[tuple[str, str]]:
        """The instruments it covers now, each with an alta open (§7.3.3): the recorder keeps
        recording them also out of the universe, until their last baja."""
        return frozenset(self._cubiertos)

    @property
    def prometidas(self) -> frozenset[tuple[str, str]]:
        """The instruments with an alta open that promises depth 50 (F5E3C2-01)."""
        return frozenset(
            (a.market, a.symbol) for i, a in self._altas.items() if i in self._prometen
        )

    @property
    def retenidas(self) -> int:
        """The rows it holds to write (§7.3.8): not sealed yet, selected for the next batch,
        and those of the batch not confirmed. The ring is bounded by its time (``ANILLO``)."""
        pending = len(self._pendiente.filas()) if self._pendiente is not None else 0
        return len(self._sin_sellar) + len(self._listas) + pending

    @property
    def mas_antigua(self) -> datetime | None:
        """The reading of the oldest row it holds to write (§7.3.8): of the batch not
        confirmed (its mark, if it has no row), selected for the next batch or not sealed.
        None if it holds nothing to write."""
        found = [r.recibido for r in self._sin_sellar] + [r.recibido for r in self._listas]
        if self._pendiente is not None:
            rows = self._pendiente.filas()
            found += [r.recibido for r in rows] if rows else [self._pendiente.hasta]
        return min(found, default=None)

    def frontera(self, market: str, at: datetime) -> None:
        """Everything of ``market`` received before ``at`` is already in. A frontier never
        goes back."""
        at = as_utc(at, "frontera")
        if market not in self._markets:
            raise AlimentoError(f"a frontier of an unknown market: {market}")
        self._frontera[market] = max(at, self._frontera.get(market, at))

    def reconexion(self, market: str, at: datetime) -> None:
        """The connection of ``market`` is up again at ``at``: an alta never opens its
        coverage before it (§7.3.3)."""
        self._reconexion[market] = max(as_utc(at, "reconexion"), self._reconexion[market])
        self._esperan = {key for key in self._esperan if key[0] != market}

    def espera(self, instrumentos: Iterable[tuple[str, str]]) -> None:
        """These have just been asked for in a connection that goes on (02 §7.6.2): until
        ``suscrito`` some of their channels may not be there, and no coverage opens."""
        self._esperan |= set(instrumentos)

    def suscrito(self, market: str, at: datetime) -> None:
        """The connection of ``market`` has all it was asked for at ``at``: the coverage of
        those that waited never opens before it. The others notice nothing."""
        at = as_utc(at, "suscrito")
        for key in [k for k in self._esperan if k[0] == market]:
            self._esperan.discard(key)
            self._suscrito[key] = at

    def interes(self, altas: Iterable[Alta], bajas: Iterable[int]) -> None:
        """What the recorder reads of ``feed_interest`` (each second): the altas without an
        answer yet, and the altas whose baja it reads. An alta comes no later than its baja;
        a baja of an alta not held open closes nothing."""
        for alta in altas:
            if alta.interest_id not in self._respondidas and alta not in self._nuevas:
                self._nuevas.append(alta)
        for alta_id in bajas:
            if alta_id not in self._bajas:
                self._bajas.append(alta_id)

    # -- the batch ---------------------------------------------------------------------------

    def _sellar(self) -> None:
        if any(m not in self._frontera for m in self._markets):
            return
        sealed = _second(min(self._frontera.values()))
        if sealed <= self._sellado:
            return
        now, later = [], []
        for row in self._sin_sellar:
            (now if row.recibido < sealed else later).append(row)
        for row in now:  # a row behind a frontier never comes again
            key = _clave(row)
            if key is not None:
                self._claves.pop(key, None)
        self._sin_sellar = later
        self._sellado = sealed
        for row in seleccion(now):
            if isinstance(row, Prueba | Desconexion):
                self._listas.append(row)
                continue
            key = _instrumento(row)
            if key in self._cubiertos:
                self._listas.append(row)
            if key in self._universo or key in self._cubiertos:
                self._anillo.setdefault(key, deque()).append(row)
        floor = sealed - ANILLO
        for ring in self._anillo.values():
            while ring and ring[0].recibido < floor:
                ring.popleft()

    def _responder(self, hasta: datetime) -> tuple[list[Respuesta], list[Fila]]:
        answers: list[Respuesta] = []
        rows: list[Fila] = []
        for alta in self._nuevas:
            key = (alta.market, alta.symbol)
            covered = self._cubiertos.get(key)
            if alta.recorded_at < self.arranque:
                answers.append(
                    Respuesta(alta.interest_id, *key, "imposible", cause="grabador_parado")
                )
                continue
            if covered is None:
                floor = max(self.arranque, self._reconexion[alta.market])
                floor = max(floor, self._escrito.get(key, floor))  # written before: never again
                floor = max(floor, self._suscrito.get(key, floor))
                ring = [r for r in self._anillo.get(key, ()) if r.recibido >= floor]
                if not ring or key in self._esperan:
                    answers.append(
                        Respuesta(alta.interest_id, *key, "imposible", cause="sin_datos_validos")
                    )
                    continue
                rows += ring
                covered = self._cubiertos[key] = _Cubierto(desde=ring[0].recibido)
            covered.altas.add(alta.interest_id)
            self._altas[alta.interest_id] = alta
            l50 = key in self._l50
            if l50:
                self._prometen.add(alta.interest_id)
            answers.append(
                Respuesta(alta.interest_id, *key, "abierta", desde=covered.desde, l50=l50)
            )
        for alta_id in self._bajas:
            alta = self._altas.pop(alta_id, None)
            if alta is None:
                continue
            self._prometen.discard(alta_id)
            key = (alta.market, alta.symbol)
            answers.append(Respuesta(alta_id, *key, "cerrada", hasta=hasta))
            covered = self._cubiertos[key]
            covered.altas.discard(alta_id)
            if not covered.altas:
                del self._cubiertos[key]
                self._escrito[key] = hasta
                if key not in self._universo:
                    self._anillo.pop(key, None)
        self._bajas = []
        return answers, rows

    def lote(self) -> Lote | None:
        """The next batch to write; the same one again until it is acknowledged. None if
        nothing would change: no row, no answer and the mark where it was."""
        if self._pendiente is not None:
            return self._pendiente
        _require(self._ultimo < INT8_MAX, "no batch_id is left in int8")
        self._sellar()
        hasta = self._sellado  # never before the last mark: it starts at the start
        closing = any(a in self._altas for a in self._bajas)
        if not (self._listas or self._nuevas or closing) and hasta == self._marca:
            return None
        most = len(self._listas) + self.tamano_anillo() + len(self._nuevas) + len(self._bajas)
        _require(most <= INT4_MAX, "the counts of a batch are int4")  # a bound, before answers
        answers, ring_rows = self._responder(hasta)
        rows = ring_rows + self._listas
        parts = {
            "operaciones": tuple(r for r in rows if isinstance(r, Operacion)),
            "marks": tuple(r for r in rows if isinstance(r, Mark)),
            "libros": tuple(r for r in rows if isinstance(r, Libro)),
            "pruebas": tuple(r for r in rows if isinstance(r, Prueba)),
            "desconexiones": tuple(r for r in rows if isinstance(r, Desconexion)),
            "cobertura": tuple(answers),
        }
        head = {
            "batch_id": self._ultimo + 1,
            "previous": self._ultimo or None,
            "hasta": hasta,
            "lost": self._perdido,
        }
        canonical = head | {k: [_canonica(r) for r in v] for k, v in parts.items()}
        self._pendiente = Lote(
            batch_id=self._ultimo + 1,
            previous=self._ultimo or None,
            hasta=hasta,
            lost=self._perdido,
            operaciones=parts["operaciones"],
            marks=parts["marks"],
            libros=parts["libros"],
            pruebas=parts["pruebas"],
            desconexiones=parts["desconexiones"],
            cobertura=parts["cobertura"],
            sha256=huella(canonical),
        )
        self._listas = []
        self._respondidas |= {a.interest_id for a in self._nuevas}
        self._nuevas = []
        return self._pendiente

    def escrito(self, lote: Lote) -> None:
        """The batch is committed: the next one names it."""
        if self._pendiente is None or lote is not self._pendiente:
            raise AlimentoError("only the batch given can be acknowledged")
        self._ultimo = lote.batch_id
        self._marca = lote.hasta
        self._perdido = None
        self._pendiente = None

    @property
    def marca(self) -> datetime | None:
        """The mark of the last batch written."""
        return self._marca

    def tamano_anillo(self) -> int:
        """The rows held in the ring: its limit is the service's (§7.3.8)."""
        return sum(len(ring) for ring in self._anillo.values())
