"""The calibration of Kraken from end to end over a synthetic world (02 §7.12.6 and §7.12.10,
F5K2-03 and F5K2-04): one contract with its 14 days complete is in the set; one below the 80 % of
them, and one without marks in the development, are out, each one with its reason; a family with
less than 100 trades has no horizon. And nothing outside the two windows is read."""

from __future__ import annotations

import hashlib
import json
import socket
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from kbot.capa import parametros
from kbot.capa.captura import INDEX, KRAKEN_CONTRACTS, KRAKEN_FEES, CapturaNoValida
from kbot.core.instancia import INSTANCES
from kbot.core.jcs import canonicalize
from kbot.ingest.comisiones import Recibida, observacion
from kbot.kraken.comisiones_publicas import guarda
from kbot.market.last_candles import Ohlcv
from kbot.risk.params import RiskParameters
from tests.unit.backtest.history import write_days
from tests.unit.capa.test_captura_kraken import contratos, tablas
from tests.unit.test_calibrar_riesgo import LAST, _gz, _hashes, _pg, _price
from tools import calibrar_kraken
from tools.calibracion import desarrollo, grabador
from tools.calibracion.horizonte import Operacion
from tools.calibracion.lector import VENTANAS, FueraDeVentana, Ventana
from tools.calibrar_riesgo import EntradaNoValida, Salida

REPO = Path(__file__).resolve().parents[2]
DEVELOPMENT = VENTANAS["desarrollo"]
M = timedelta(minutes=1)
G = date(2027, 1, 9)
START = datetime.combine(G, time(), UTC)
CUT = START + timedelta(days=14)
CAPTURED = CUT - timedelta(days=2)
VENTANA = Ventana(START, CUT)
DAYS, MINUTES = 14, 14 * 1440
WHOLE, HOLES, BLIND = "PFWHOLEUSD", "PFHOLESUSD", "PFBLINDUSD"
CONTRACTS = (BLIND, HOLES, WHOLE)
GEMELOS = ("PFAUSD", "PFBUSD", "PFCUSD")  # as WHOLE, once it is measured
OPENED = datetime(2026, 1, 30, tzinfo=UTC)  # the last two days of the development
LIVED = (date(2026, 1, 30), date(2026, 1, 31))
LATER = datetime(2026, 2, 10, tzinfo=UTC)  # HOLES: after the development, that says nothing of it
KEPT = {WHOLE: MINUTES, HOLES: MINUTES * 4 // 5 - 1, BLIND: MINUTES}  # minutes of the recorder
#: How far the mark is above the last price: more in the recorder, or more in the development.
ABOVE = {"grabador": Decimal("0.05"), "desarrollo": Decimal("0.40")}


def _extraction(folder: Path) -> None:
    last, mark, books, channels = [], [], [], {}
    for symbol in CONTRACTS:
        for i in range(KEPT[symbol]):
            t, p = START + i * M, _price(i)
            row = [str(p), str(p + Decimal("0.3")), str(p - Decimal("0.3")), str(p)]
            last.append(["FUTURES", symbol, _pg(t), *row, "cerrada_rest", ""])
            marked = str(p + ABOVE["grabador"])
            mark.append(["FUTURES", symbol, _pg(t), marked, "cerrada_rest"])
            size = str(3000 + (i % 17) * 200)
            sides = [
                json.dumps([[str(p + s * Decimal("0.05") * (j + 1)), size] for j in range(5)])
                for s in (-1, 1)
            ]
            published = _pg(t + timedelta(seconds=49))
            slot = _pg(t + timedelta(seconds=50))
            given = ["FUTURES", symbol, "5", _pg(t), slot, str(i), published]
            if symbol == WHOLE:  # its 50 levels; in 2 % of the minutes the first 5 are not enough
                deep = [json.loads(side) for side in sides]
                for s, levels in zip((-1, 1), deep, strict=True):
                    if i % 50 == 0:
                        levels[:] = [[price, "1"] for price, _ in levels]
                    levels.append([str(p + s * Decimal("0.30")), "3000"])
                sides = [json.dumps(levels[:5]) for levels in deep]
                whole = [json.dumps(levels) for levels in deep]
                books.append([*given[:2], "50", *given[3:], *whole])
            books.append([*given, *sides])
    for n in range(DAYS):
        rows = [
            ["FUTURES", s, "5", str(6 * min(max(KEPT[s] - n * 1440, 0), 1440))] for s in CONTRACTS
        ]
        rows.append(["FUTURES", WHOLE, "50", str(6 * 1440)])
        # one of 50 in less than 80 % of the window is not used
        rows.append(["FUTURES", BLIND, "50", str(6 * 1440 * 4 // 5 - (n == 0))])
        channels[G + timedelta(days=n)] = rows
    _gz(folder / "velas_last" / "todo.csv.gz", LAST, last)
    _gz(folder / "velas_mark" / "todo.csv.gz", "market,symbol,open_time,close,state", mark)
    header = "market,symbol,depth,minute_start,slot_start,sequence,published_at,bids,asks"
    _gz(folder / "libros" / "todo.csv.gz", header, books)
    for day, rows in channels.items():
        _gz(folder / "canales" / f"{day}.csv.gz", "market,symbol,depth,intervalos", rows)
    evaluated = _pg(START + timedelta(days=DAYS) - timedelta(seconds=30))
    _gz(
        folder / "universo.csv.gz",
        "evaluated_at,market,symbol,rank,in_universe,l50_candidate",
        [[evaluated, "FUTURES", s, str(n + 1), "t", "f"] for n, s in enumerate(CONTRACTS)],
    )
    _gz(
        folder / "metadatos.csv.gz",
        "market,symbol,observed_at,tick_size,quantity_step,multiplier,first_open_date",
        [
            [
                "FUTURES",
                s,
                _pg(at),
                "0.01",
                "0.1",
                "1",
                (LATER if s == HOLES else OPENED).isoformat(),
            ]
            for s in CONTRACTS
            for at in (START - M, START + timedelta(days=DAYS, minutes=20))
        ],
    )
    _fees(folder)
    _hashes(folder)


def _fees(
    folder: Path, at: datetime = CAPTURED, more: Mapping[str, bytes] | None = None, **changes: str
) -> None:
    """The daily capture as the recorder keeps it."""
    every = [f"PF_{n}USD" for n in range(9000)]  # as long as the real one
    every += [f"PF_{s.removeprefix('PF')}" for s in (*CONTRACTS, *GEMELOS)]
    files = {KRAKEN_FEES: tablas(), KRAKEN_CONTRACTS: contratos(*every)} | (more or {})
    given = json.loads(observacion([Recibida(n, f"https://k/{n}", at, c) for n, c in files.items()],
                                   ["FUTURES"]))  # fmt: skip
    row = {"received_at": _pg(at), "body_sha256": given["body_sha256"], "body": given["body"]}
    row |= changes
    header = "received_at,body_sha256,body"
    _gz(folder / "comisiones.csv.gz", header, [[row[name] for name in header.split(",")]])


def _history(root: Path) -> None:
    for serie, above in (("last", Decimal(0)), ("mark", ABOVE["desarrollo"])):
        days: dict[tuple[str, str, date], list[Ohlcv]] = {}
        for symbol in CONTRACTS:
            if symbol == HOLES or (symbol, serie) == (BLIND, "mark"):
                continue
            # the day of the validation is there, and is never read
            for day in (*LIVED, date(2026, 2, 1)):
                first = datetime.combine(day, time(), UTC)
                prices = [(first + i * M, _price(i) + above) for i in range(1440)]
                days["FUTURES", symbol, day] = [
                    Ohlcv(t, p, p + 1, p - 1, p, Decimal(1), Decimal(100)) for t, p in prices
                ]
        write_days(root / serie, days)


ENTRADAS = calibrar_kraken.Entradas(
    version="k1",
    desde=G,
    extraccion=Path("extraccion"),
    historico=Path("historico"),
    repositorio=REPO,
    commit="a" * 40,
    codigo="c" * 64,
    commit_extraccion="b" * 40,
)


@dataclass
class Mundo:
    carpeta: Path

    def entradas(self, **changes: Any) -> calibrar_kraken.Entradas:
        folders = {name: self.carpeta / name for name in ("extraccion", "historico")}
        return replace(ENTRADAS, **(folders | changes))


@pytest.fixture(scope="module")
def mundo(tmp_path_factory: pytest.TempPathFactory) -> Mundo:
    base = tmp_path_factory.mktemp("kraken")
    _extraction(base / "extraccion")
    _history(base / "historico")
    return Mundo(base)


def _trades(n: int) -> list[Operacion]:
    return [Operacion("FUTURES", START, START + 30 * M, "objetivo") for _ in range(n)]


@dataclass
class Hecho:
    medido: calibrar_kraken.Medido
    pedidas: list[dict[str, Any]]

    @property
    def uno(self) -> Salida:
        """What comes out of the world as it is: only one instrument is in."""
        return calibrar_kraken.decide(ENTRADAS, self.medido)

    def con(self, number: int, version: str = "k1") -> Salida:
        """With that many instruments in, each like the one that is."""
        whole = next(r for r in self.medido.resultados if r.symbol == WHOLE)
        others = [r for r in self.medido.resultados if r.symbol != WHOLE]
        twins = [replace(whole, symbol=name) for name in (WHOLE, *GEMELOS)[:number]]
        measured = replace(self.medido, resultados=[*others, *twins])
        return calibrar_kraken.decide(replace(ENTRADAS, version=version), measured)

    @property
    def salida(self) -> Salida:
        return self.con(3)


@pytest.fixture(scope="module")
def hecho(mundo: Mundo) -> Hecho:
    """The set, with the trades of each family put by hand: 100, 99 and none."""
    asked: list[dict[str, Any]] = []
    left = [_trades(100), _trades(99)]

    def trades(fichas: Sequence[Any], commit: str, root: Path, *rest: Any, **options: Any) -> Any:
        asked.append({"root": root, "instrumentos": rest[0], "comisiones": rest[1], **options})
        (ficha,) = fichas
        version = calibrar_kraken.strategy_version(commit, ficha.params.as_json())
        return {(ficha.family, version): left.pop(0) if left else []}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(desarrollo, "futures_trades", trades)
        return Hecho(calibrar_kraken.measure(mundo.entradas()), asked)


def _rows(salida: Salida) -> dict[str, Any]:
    return {r["simbolo"]: r for r in salida.cifras["instrumentos"]}  # type: ignore[attr-defined]


def test_the_contract_with_everything_is_in_and_the_others_say_why_not(hecho: Hecho) -> None:
    rows = _rows(hecho.salida)
    assert {s: r["dentro"] for s, r in rows.items()} == {WHOLE: True, HOLES: False, BLIND: False}
    holes, blind = rows[HOLES]["por_que_fuera"], rows[BLIND]["por_que_fuera"]
    assert "g grabador 60 s: cobertura insuficiente" in holes
    assert not any("desarrollo" in reason for reason in holes)
    applies = {s: r["desarrollo_aplicable"] for s, r in rows.items()}
    assert applies == {WHOLE: True, HOLES: False, BLIND: True}
    assert len(blind) == 2 and all(r.startswith("b_d ") and "desarrollo" in r for r in blind)
    params = hecho.salida.params
    assert params is not None and params.exchange == "kraken"
    assert set(params.g_1m) == {WHOLE, *GEMELOS[:2]}
    assert params.spot_fee_table.pairs == {} and params.version == "k1"


@pytest.mark.parametrize("version", ["k1", "k2"])
@pytest.mark.parametrize("number", [0, 1, 2, 3, 4])
def test_with_less_than_three_instruments_there_is_no_set(
    hecho: Hecho,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    number: int,
    version: str,
) -> None:
    """The order, from its arguments to what it leaves: the record and the figures always, and the
    set only if it can be adopted (F5K2-08)."""
    whole = hecho.con(number, version)
    monkeypatch.setattr(calibrar_kraken, "repository_commit", lambda _: "a" * 40)
    monkeypatch.setattr(calibrar_kraken, "code_identity", lambda *_: "c" * 64)
    monkeypatch.setattr(calibrar_kraken, "measure", lambda *_: hecho.medido)
    monkeypatch.setattr(calibrar_kraken, "decide", lambda *_: whole)
    folder = tmp_path / "captura"
    ended = calibrar_kraken.main(
        [f"--version={version}", f"--desde={G}", "--extraccion=x", "--historico=x",
         "--commit-extraccion=" + "b" * 40, f"--captura={folder}", f"--repositorio={tmp_path}"]
    )  # fmt: skip
    said = capsys.readouterr()
    left = {p.name for p in tmp_path.rglob("*.json") if p.parent != folder}
    kept = {f"registro_{version}.json", f"cifras_{version}.json"}
    record = json.loads(next(tmp_path.rglob(f"registro_{version}.json")).read_bytes())
    figures = json.loads(next(tmp_path.rglob(f"cifras_{version}.json")).read_bytes())
    assert len(figures["dentro"]) == number
    if number < 3:
        after = {
            "k1": "se repite una vez, k2, con 30 días",
            "k2": "con 30 días: se informa, y no hay una tercera",
        }[version]
        assert (ended, left) == (3, kept), said
        assert f"quedan {number} instrumentos" in said.err and after in said.err
        assert record["conjunto"] is None and figures["conjunto"] is None
        assert "huella" not in said.out
        return
    assert (ended, left, said.err) == (0, kept | {f"parametros_{version}.json"}, "")
    (path,) = (tmp_path / "config" / "riesgo").iterdir()
    params = RiskParameters.model_validate_json(path.read_bytes())
    assert params.version == version and len(params.g_1m) == number
    assert record["conjunto"]["huella"] == params.fingerprint() == figures["conjunto"]


def test_exactly_the_80_percent_is_enough_and_one_minute_less_is_not(hecho: Hecho) -> None:
    row = _rows(hecho.salida)[HOLES]
    measures = {(m["parametro"], m["fuente"], m["horizonte"]): m for m in row["medidas"]}
    found = measures["g", "grabador", 60]
    windows = MINUTES - 1  # the first minute has none before it
    assert found["poblacion"] == windows and not found["suficiente"]
    assert Fraction(found["cobertura"]) < Fraction(4, 5)
    whole = {
        (m["parametro"], m["fuente"], m["horizonte"]): m
        for m in _rows(hecho.salida)[WHOLE]["medidas"]
    }
    assert whole["g", "grabador", 60]["poblacion"] == windows
    assert whole["b_d largo", "grabador", None]["poblacion"] == MINUTES
    # of the development, only what there is since its opening
    assert whole["b_d largo", "desarrollo", None]["poblacion"] == 2 * 1440


def test_the_books_are_those_of_50_levels_if_there_are_and_if_not_those_of_5(hecho: Hecho) -> None:
    rows = _rows(hecho.salida)
    whole, blind, holes = (rows[s]["canal"] for s in (WHOLE, BLIND, HOLES))
    assert (whole["niveles"], blind["niveles"], holes["niveles"]) == (50, 5, 5)
    # those of 5 of the same minutes are not counted, nor is one that they do not cover
    assert rows[WHOLE]["libros"] == {"muestras": MINUTES, "censurados": 0}
    assert whole["dias_por_debajo_del_80"] == []
    assert holes["dias_por_debajo_del_80"] == ["2027-01-20", "2027-01-21", "2027-01-22"]


def test_a_contract_that_opens_within_the_given_window_has_nothing_before_it() -> None:
    key, window = ("FUTURES", WHOLE), Ventana(START, CUT)
    evidence = calibrar_kraken.base.evidence_of(key, {key: START + 5 * M}, CUT)
    serie = grabador.empty(evidence, grabador.Rejilla(window))
    assert len(serie.excluded) == MINUTES
    assert [i for i, out in enumerate(serie.excluded) if out] == [0, 1, 2, 3, 4]


def test_a_universe_with_spot_stops_it(mundo: Mundo, monkeypatch: pytest.MonkeyPatch) -> None:
    given = [("FUTURES", WHOLE), ("SPOT", "BTC-USD")]
    monkeypatch.setattr(calibrar_kraken.base, "universe", lambda *_: given)
    with pytest.raises(EntradaNoValida, match="solo tiene Futures"):
        calibrar_kraken.calibrate(mundo.entradas())


def test_the_basis_is_the_greater_of_the_two_sources(hecho: Hecho) -> None:
    by_source = {
        (m["parametro"], m["fuente"]): Fraction(m["valor"])
        for m in _rows(hecho.salida)[WHOLE]["medidas"]
        if m["parametro"].startswith("b_d")
    }
    assert len(by_source) == 4
    params = hecho.salida.params
    assert params is not None
    for side, kept in (("largo", params.b_d[WHOLE].long), ("corto", params.b_d[WHOLE].short)):
        both = {by_source[f"b_d {side}", s] for s in ("grabador", "desarrollo")}
        assert abs(Fraction(kept) - max(both)) <= Fraction(1, 10**6), side
    assert by_source["b_d corto", "grabador"] != by_source["b_d corto", "desarrollo"]


def test_a_family_without_a_hundred_trades_has_no_horizon(hecho: Hecho) -> None:
    params = hecho.salida.params
    families = hecho.salida.cifras["t_max"]
    assert isinstance(families, dict) and params is not None
    assert [f["operaciones"] for f in families.values()] == [100, 99, 0]
    first = next(iter(families))
    assert set(params.t_max_seconds) == {first}
    assert all(f["segundos"] is None and f["razon"] for n, f in families.items() if n != first)


def test_the_engine_is_asked_as_kraken_needs(hecho: Hecho, mundo: Mundo) -> None:
    for asked in hecho.pedidas:
        assert asked["hereda_apertura"] is True  # KS3
        assert asked["root"] == mundo.carpeta / "historico" / "last"
        assert [s for _, s in asked["instrumentos"]] == [BLIND, WHOLE]
        assert {f.taker for f in asked["comisiones"].values()} == {Decimal("0.0005")}
    assert len(hecho.pedidas) == 3


def test_with_the_engine_itself_and_without_network_it_measures_the_same(
    mundo: Mundo, hecho: Hecho, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("the calibration uses no network")

    monkeypatch.setattr(socket, "socket", no_network)
    out, paths = calibrar_kraken.run(mundo.entradas(), tmp_path, tmp_path / "captura_k1")
    # all but the horizons, that there were given by hand; and with one instrument, no set
    assert out.cifras["instrumentos"] == hecho.uno.cifras["instrumentos"]
    assert out.conjunto is None and len(paths) == 5
    assert not list(tmp_path.rglob("parametros_*"))
    record = json.loads(
        (tmp_path / "docs" / "informes" / "calibracion" / "registro_k1.json").read_bytes()
    )
    ends = (START + timedelta(days=14)).isoformat()
    assert record["ventanas"]["grabador"] == {"inicio": START.isoformat(), "fin": ends}
    assert record["corte"] == ends
    read = record["lector"]
    assert read["desarrollo"][WHOLE]["ultimo"] == (DEVELOPMENT.fin - M).isoformat()
    assert read["desarrollo_mark"][WHOLE]["minutos"] == 2 * 1440
    assert BLIND not in read["desarrollo_mark"]
    assert set(record["historico"]) == {"last", "mark"}
    with pytest.raises(EntradaNoValida, match="una sola vez"):
        calibrar_kraken.write(out, tmp_path)
    with pytest.raises(EntradaNoValida, match="ya está"):
        calibrar_kraken.run(mundo.entradas(), tmp_path / "otra", tmp_path / "captura_k1")


def test_the_simulated_takes_what_it_writes(
    hecho: Hecho, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What was written, with its approval, is a set that a process of Kraken proposes; and not
    with a capture that is another one."""
    root, whole = tmp_path, hecho.salida
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(calibrar_kraken, "measure", lambda *_: hecho.medido)
        patch.setattr(calibrar_kraken, "decide", lambda *_: whole)
        calibrar_kraken.run(ENTRADAS, root, root / "captura_k1")
    monkeypatch.setattr(parametros, "INSTANCE", INSTANCES["kraken"])
    made = root / "config" / "riesgo" / "parametros_k1.json"
    record = root / "docs" / "informes" / "calibracion" / "registro_k1.json"
    assert made.exists()  # with too few instruments there is no set
    approved = {
        "version": "k1",
        "huella": RiskParameters.model_validate_json(made.read_bytes()).fingerprint(),
        "dictamen": "d" * 40,
        "huella_registro": hashlib.sha256(record.read_bytes()).hexdigest(),
    }
    listing = root / "aprobados.json"
    listing.write_text(json.dumps({"aprobados": [approved]}), encoding="utf-8")
    folder = root / "captura_k1"
    given = parametros.propuesta(made, listing, record, folder)
    assert given.parametros.version == "k1" and given.identidades["FUTURES", "PF7USD"]
    index = folder / "captura.json"
    index.write_bytes(index.read_bytes() + b" ")
    with pytest.raises(parametros.PropuestaInvalida, match="no son los del registro"):
        parametros.propuesta(made, listing, record, folder)


def test_a_minute_outside_the_given_window_stops_it(mundo: Mundo, tmp_path: Path) -> None:
    for moved in (-1, 1):
        entradas = mundo.entradas(desde=G + timedelta(days=moved))
        with pytest.raises((FueraDeVentana, EntradaNoValida)):
            calibrar_kraken.run(entradas, tmp_path, tmp_path / "captura_k1")
    assert not list(tmp_path.iterdir())


def test_there_is_a_second_version_of_30_days_and_no_third(mundo: Mundo) -> None:
    assert mundo.entradas(version="k2").ventana.fin == START + timedelta(days=30)
    for version in ("k3", "v3", "k0", ""):
        with pytest.raises(EntradaNoValida):
            calibrar_kraken.calibrate(mundo.entradas(version=version))


def test_two_openings_or_one_without_its_zone_stop_it(mundo: Mundo, tmp_path: Path) -> None:
    header = "market,symbol,observed_at,tick_size,quantity_step,multiplier,first_open_date"
    for given in (["2026-01-30T00:00:00Z", "2026-01-31T00:00:00Z"], ["2026-01-30T00:00:00"]):
        rows = [["FUTURES", WHOLE, _pg(START), "1", "1", "1", text] for text in given]
        _gz(tmp_path / "metadatos.csv.gz", header, rows)
        with pytest.raises(EntradaNoValida):
            calibrar_kraken.metadatos(tmp_path, [("FUTURES", WHOLE)])


def test_only_a_whole_capture_of_before_the_cut_gives_the_fee(tmp_path: Path) -> None:
    _fees(tmp_path)
    fee = calibrar_kraken.comision(tmp_path, VENTANA)
    assert fee.tomador == Decimal("0.0005") and set(fee.respuestas) == {
        KRAKEN_FEES,
        KRAKEN_CONTRACTS,
    }
    with pytest.raises(CapturaNoValida, match="corte"):
        calibrar_kraken.comision(tmp_path, Ventana(START, CAPTURED))
    _fees(tmp_path, body_sha256="0" * 64)
    with pytest.raises(CapturaNoValida, match="guardó"):
        calibrar_kraken.comision(tmp_path, VENTANA)
    _gz(tmp_path / "comisiones.csv.gz", "received_at,body_sha256,body", [])
    with pytest.raises(CapturaNoValida, match="0 capturas"):
        calibrar_kraken.comision(tmp_path, VENTANA)


@pytest.mark.parametrize("name", ["../nota", "a/b", "a\\b", "C:x", ".x", ".."])
def test_a_capture_that_names_a_path_is_refused(tmp_path: Path, name: str) -> None:
    """Though its own index has it, with its sum."""
    _fees(tmp_path, more={"nota.txt": b"x"})
    assert "nota.txt" in calibrar_kraken.comision(tmp_path, VENTANA).respuestas
    _fees(tmp_path, more={name: b"x"})
    with pytest.raises(CapturaNoValida, match="nombres de archivo"):
        calibrar_kraken.comision(tmp_path, VENTANA)


def _by_hand(folder: Path, *at: datetime) -> Path:
    """What ``kbot.kraken.comisiones_publicas`` leaves, and an extraction without a capture."""
    named = contratos("PF_WHOLEUSD", "PF_AUSD", "PF_BUSD", "PF_CUSD")
    contents = {KRAKEN_FEES: tablas(), KRAKEN_CONTRACTS: named}
    times = at if len(at) == 2 else at * 2
    answers = zip(contents.items(), times, strict=True)
    made = folder / f"a_mano_{len(list(folder.iterdir()))}"
    guarda(made, [Recibida(n, f"https://k/{n}", t, c) for (n, c), t in answers])
    _gz(folder / "comisiones.csv.gz", "received_at,body_sha256,body", [])
    return made


def test_a_capture_by_hand_is_the_one_of_the_recorder_and_says_what_it_is(tmp_path: Path) -> None:
    made = _by_hand(tmp_path, START, CUT - timedelta(microseconds=1))
    fee = calibrar_kraken.comision(tmp_path, VENTANA, made)
    assert fee.tomador == Decimal("0.0005") and fee.identidades["FUTURES", WHOLE]
    assert fee.archivos == {p.name: p.read_bytes() for p in made.iterdir()}
    assert fee.registro().get("origen") == "a mano"
    texts = {name: body.decode() for name, body in fee.archivos.items()}
    assert fee.registro()["fila"] == hashlib.sha256(canonicalize(texts)).hexdigest()
    _fees(tmp_path)
    assert "origen" not in calibrar_kraken.comision(tmp_path, VENTANA).registro()


def test_a_capture_by_hand_does_not_replace_that_of_the_recorder(tmp_path: Path) -> None:
    made = _by_hand(tmp_path, CAPTURED)
    _fees(tmp_path)
    with pytest.raises(CapturaNoValida, match="sobra"):
        calibrar_kraken.comision(tmp_path, VENTANA, made)


@pytest.mark.parametrize(
    "at",
    [(START - timedelta(microseconds=1), CAPTURED), (CAPTURED, CUT), (CUT, CAPTURED),
     (CAPTURED, START - timedelta(days=9))],
    ids=["before", "at the cut", "the first at the cut", "long before"],
)  # fmt: skip
def test_each_answer_by_hand_is_of_the_window(tmp_path: Path, at: tuple[datetime, ...]) -> None:
    with pytest.raises(CapturaNoValida, match="ventana"):
        calibrar_kraken.comision(tmp_path, VENTANA, _by_hand(tmp_path, *at))


@pytest.mark.parametrize("name", [INDEX, KRAKEN_FEES, KRAKEN_CONTRACTS])
@pytest.mark.parametrize("body", [None, b"", b"{}", b"\xff", b"{", b"[7]"])
def test_a_capture_by_hand_that_is_not_whole_writes_nothing(
    hecho: Hecho,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    body: bytes | None,
) -> None:
    (tmp_path / "extraccion").mkdir()
    made = _by_hand(tmp_path / "extraccion", CAPTURED)

    def measured(e: calibrar_kraken.Entradas, _inner: object) -> calibrar_kraken.Medido:
        fee = calibrar_kraken.comision(e.extraccion, e.ventana, e.comisiones)
        return replace(hecho.medido, comision=fee)

    good = (made / name).read_bytes()
    if body is None:
        (made / name).unlink()
    else:
        (made / name).write_bytes(body)
    asked = f"--comisiones={made}"
    said: object
    try:
        said = _ordered(tmp_path, monkeypatch, measured, "k1", asked)
    except (ValueError, KeyError, TypeError) as error:
        said = error
    assert said == (4, []), f"{name} with {body!r}: {said!r}"
    (made / name).write_bytes(good)
    (made / "nota.txt").write_bytes(b"x")
    assert _ordered(tmp_path, monkeypatch, measured, "k1", asked) == (4, [])
    (made / "nota.txt").unlink()
    (made / "nota").mkdir()
    assert _ordered(tmp_path, monkeypatch, measured, "k1", asked) == (4, [])
    (made / "nota").rmdir()
    assert _ordered(tmp_path, monkeypatch, measured, "k1", f"{asked}_no_esta") == (4, [])
    ended, left = _ordered(tmp_path, monkeypatch, measured, "k1", asked)
    assert ended in (0, 3) and {INDEX, KRAKEN_FEES, KRAKEN_CONTRACTS} <= set(left)


def _ordered(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    measured: Callable[..., Any],
    version: str = "k1",
    *more: str,
) -> tuple[int, list[str]]:
    """The order over the extraction of the folder: how it ended, and all that it left."""
    monkeypatch.setattr(calibrar_kraken, "repository_commit", lambda _: "a" * 40)
    monkeypatch.setattr(calibrar_kraken, "code_identity", lambda *_: "c" * 64)
    monkeypatch.setattr(calibrar_kraken, "measure", measured)
    root = folder / "repo"
    ended = calibrar_kraken.main(
        [f"--version={version}", f"--desde={G}", f"--extraccion={folder / 'extraccion'}",
         "--historico=x", "--commit-extraccion=" + "b" * 40, f"--captura={root / 'captura'}",
         f"--repositorio={root}", *more]
    )  # fmt: skip
    return ended, sorted(p.name for p in root.rglob("*"))


@pytest.mark.parametrize(
    "extra",
    [{"../nota": "x"}, {"a/b": "x"}, {"a\\b": "x"}, {"C:x": "x"}, {".": "x"}, {"": "x"},
     {"nota.txt": "x"}, {"nota.txt": 7}],
)  # fmt: skip
def test_a_capture_with_something_else_writes_nothing(
    hecho: Hecho, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any]
) -> None:
    """Its answers and its index are good: what is refused is what comes with them, before the
    first file is written (F5K2-09)."""
    _fees(tmp_path / "extraccion")
    (row,) = grabador.rows(tmp_path / "extraccion" / "comisiones.csv.gz")
    body = json.dumps(json.loads(row["body"]) | extra)
    _fees(tmp_path / "extraccion", body=body, body_sha256=hashlib.sha256(body.encode()).hexdigest())

    def measured(e: calibrar_kraken.Entradas, _inner: object) -> calibrar_kraken.Medido:
        return replace(
            hecho.medido, comision=calibrar_kraken.comision(e.extraccion, e.ventana, e.comisiones)
        )

    assert _ordered(tmp_path, monkeypatch, measured) == (4, [])


@pytest.mark.parametrize(
    "bad",
    [None, b"", b"{", b"[]", b'{"result": "error", "instruments": []}',
     b'{"result": "success"}', b'{"result": "success", "instruments": 7}',
     b'{"result": "success", "instruments": [{"name": "PF_XBTUSD"}]}',
     contratos(), contratos("PF_1USD"),
     contratos("PF_WHOLEUSD", "PF_WHOLEUSD", "PF_AUSD", "PF_BUSD")],
    ids=["absent", "empty", "cut", "a list", "an error", "without them", "a number",
         "without its name", "none", "another", "one twice"],
)  # fmt: skip
def test_a_capture_without_its_contracts_writes_nothing(
    hecho: Hecho, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: bytes | None
) -> None:
    """Its index and its sums are good, and the fee is read: but the set could not be adopted with
    it, or one of its instruments would have no fee (F5K2-11)."""
    twins = [r for r in hecho.medido.resultados if r.symbol == WHOLE]
    twins += [replace(twins[0], symbol=name) for name in GEMELOS[:2]]

    def measured(e: calibrar_kraken.Entradas, _inner: object) -> calibrar_kraken.Medido:
        fee = calibrar_kraken.comision(e.extraccion, e.ventana, e.comisiones)
        return replace(hecho.medido, comision=fee, resultados=twins)

    _fees(tmp_path / "extraccion")
    (row,) = grabador.rows(tmp_path / "extraccion" / "comisiones.csv.gz")
    said = json.loads(row["body"])
    answers = json.loads(said[INDEX])["respuestas"]
    (known,) = (answer for answer in answers if answer["archivo"] == KRAKEN_CONTRACTS)
    if bad is None:
        answers.remove(known)
        del said[KRAKEN_CONTRACTS]
    else:
        known["sha256"] = hashlib.sha256(bad).hexdigest()
        said[KRAKEN_CONTRACTS] = bad.decode()
    body = json.dumps(said | {INDEX: json.dumps({"respuestas": answers})})
    _fees(tmp_path / "extraccion", body=body, body_sha256=hashlib.sha256(body.encode()).hexdigest())
    ended = _ordered(tmp_path, monkeypatch, measured)
    assert ended == (4, []), f"with its contracts {bad!r}: {ended}"
    _fees(tmp_path / "extraccion")
    ended, left = _ordered(tmp_path, monkeypatch, measured)
    assert ended == 0 and {"parametros_k1.json", KRAKEN_CONTRACTS} <= set(left), left


@pytest.mark.parametrize("version", ["k1", "k2"])
@pytest.mark.parametrize(
    "rows",
    [[(WHOLE, "t")] * 3, [(WHOLE, "t"), (GEMELOS[0], "t")] * 2,
     [(WHOLE, "t"), (GEMELOS[0], "t"), (GEMELOS[1], "t"), (WHOLE, "f")]],
    ids=["one three times", "two twice", "in and out"],
)  # fmt: skip
def test_an_instrument_twice_in_the_universe_writes_nothing(
    hecho: Hecho,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[tuple[str, str]],
    version: str,
) -> None:
    """Its rows are of one evaluation of before the cut: three rows are not three instruments
    (F5K2-10). Neither are three measures, however they came."""
    whole = next(r for r in hecho.medido.resultados if r.symbol == WHOLE)

    def measured(e: calibrar_kraken.Entradas, _inner: object) -> calibrar_kraken.Medido:
        members = calibrar_kraken.universo(e.extraccion, e.ventana.fin)
        found = [replace(whole, symbol=symbol) for _, symbol in members]
        return replace(hecho.medido, resultados=found)

    def written(rows: Sequence[tuple[str, str]]) -> None:
        header = "evaluated_at,market,symbol,rank,in_universe,l50_candidate"
        at = _pg(CUT - timedelta(seconds=30))
        given = [[at, "FUTURES", s, str(n + 1), t, "f"] for n, (s, t) in enumerate(rows)]
        _gz(tmp_path / "extraccion" / "universo.csv.gz", header, given)

    written(rows)
    ended = _ordered(tmp_path, monkeypatch, measured, version)
    assert ended == (4, []), f"with {rows}: {ended}"
    with pytest.raises(EntradaNoValida, match="las medidas: instrumentos repetidos"):
        calibrar_kraken.decide(
            replace(ENTRADAS, version=version),
            replace(hecho.medido, resultados=[replace(whole, symbol=s) for s, _ in rows]),
        )
    written([(s, "t") for s in (WHOLE, *GEMELOS[:2])])
    ended, left = _ordered(tmp_path, monkeypatch, measured, version)
    assert ended == 0 and f"parametros_{version}.json" in left, left
