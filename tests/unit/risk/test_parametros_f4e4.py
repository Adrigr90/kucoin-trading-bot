"""The library changes of F4-E4 (02 §6.11.9): an instrument is in the parameter set whole or not
at all, ``g_1m`` is of Spot and of Futures, ``T_max`` goes by family and version, and
``uncovered`` names each life of a snapshot that a set does not cover (§6.11.8)."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from kbot.core.jcs import canonicalize
from kbot.risk.costs import stress_exit
from kbot.risk.exposure import total_risk
from kbot.risk.params import NotApproved, RiskParameters, load_approved
from kbot.risk.quantize import Trace
from kbot.risk.sizing import size_entry
from kbot.risk.snapshot import Reservation
from kbot.risk.valuation import value_account
from kbot.strategies.trend import Trend
from kbot.strategies.version import code_identity, risk_version, risk_version_of, strategy_version
from tests.unit.risk.support import (
    AT,
    LIMITS,
    D,
    futures_instrument,
    futures_position,
    params,
    snapshot,
    spot_instrument,
    spot_position,
)

SYMBOLS = ("XBTUSDTM", "ETH-USDT", "ETHUSDTM")


def _size(instrument, p, *, stop: str, version: str | None = "v", family: str = "tendencia"):
    snap = snapshot((instrument,))
    return size_entry(
        snap,
        value_account(snap, p, LIMITS, Trace()),
        symbol=instrument.symbol,
        direction=1,
        stop=D(stop),
        family=family,
        strategy_version=version,
        params=p,
        limits=LIMITS,
        trace=Trace(),
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"s_min": {s: D("0.0005") for s in SYMBOLS[:2]}},  # an instrument without s_min
        {"k_atr": {**{s: D("0.48") for s in SYMBOLS}, "SOLUSDTM": D("0.48")}},  # one more
        {"kappa": {**{s: D("2") for s in SYMBOLS}, "ETH-USDT": D("0.99")}},  # κ < 1 in one
        {"b_d": {"SOLUSDTM": {"long": D("0.001"), "short": D("0.001")}}},  # b_d outside the set
        {"t_max_seconds": {"tendencia": {"v": 0}}},
    ],
)
def test_a_set_with_an_instrument_half_in_or_a_bad_value_is_refused(changes) -> None:
    with pytest.raises(ValidationError):
        params(**changes)


def test_a_version_never_takes_the_horizon_of_another() -> None:
    p = params(t_max_seconds={"tendencia": {"v1": 3600}})
    assert p.t_max_for("tendencia", "v1") == 3600
    assert p.t_max_for("tendencia", "v2") is None
    assert p.t_max_for("tendencia", None) is None
    assert p.t_max_for("breakout", "v1") is None
    result = _size(futures_instrument(), p, stop="59100", version="v2")
    assert (result.quantity, result.reason) == (None, "parametro_ausente: t_max[tendencia v2]")


def test_a_spot_pair_never_needs_the_funding_horizon() -> None:
    # F4E4-13: the same family and version without T_max, a covered Spot and a covered Futures
    p = params(t_max_seconds={"tendencia": {"v1": 3600}})
    spot = _size(spot_instrument(), p, stop="2940", version="v2")
    assert spot.quantity is not None and spot.quantity > 0
    futures = _size(futures_instrument(), p, stop="59100", version="v2")
    assert (futures.quantity, futures.reason) == (None, "parametro_ausente: t_max[tendencia v2]")
    assert p.uncovered(snapshot((spot_instrument(),), spot_positions=(spot_position(),))) == ()
    reserved = snapshot((spot_instrument(),), reservations=(_reservation("r", "ETH-USDT", "v2"),))
    assert p.uncovered(reserved) == ()


def test_g_1m_of_a_spot_pair_sizes_it_and_its_absence_rejects_it() -> None:
    covered = _size(spot_instrument(), params(), stop="2940")
    assert covered.quantity is not None and covered.quantity > 0
    outside = params(
        g_1m={"XBTUSDTM": D("0.002"), "ETHUSDTM": D("0.002")},
        s_min=D("0.0005"),
        kappa=D("2"),
        k_atr=D("0.48"),
    )
    result = _size(spot_instrument(), outside, stop="2940")
    assert (result.quantity, result.reason) == (None, "parametro_ausente: g_1m")


def test_an_instrument_outside_the_set_rejects_its_entries() -> None:
    outside = params(
        g_1m={"ETH-USDT": D("0.002"), "ETHUSDTM": D("0.002")},
        b_d={"ETHUSDTM": {"long": D("0.001"), "short": D("0.001")}},
    )
    result = _size(futures_instrument(), outside, stop="59100")
    assert (result.quantity, result.reason) == (None, "parametro_ausente: g_1m")


def test_stress_exit_without_its_instrument_is_a_named_lower_bound() -> None:
    p = params()
    value, missing = stress_exit(D("0.0001"), "XBTUSDTM", p, Trace())
    assert (value, missing) == (D("0.0005"), None)  # max(s_min, κ·s_mod)
    value, missing = stress_exit(D("0.0001"), "SOLUSDTM", p, Trace())
    assert (value, missing) == (D("0.0001"), "parametro_ausente: s_min")


def test_an_open_position_outside_the_set_makes_the_risk_a_lower_bound() -> None:
    p = params(
        g_1m={"ETH-USDT": D("0.002"), "ETHUSDTM": D("0.002")},
        b_d={"ETHUSDTM": {"long": D("0.001"), "short": D("0.001")}},
    )
    snap = snapshot((futures_instrument(),), futures_positions=(futures_position(),))
    risk = total_risk(snap, value_account(snap, p, LIMITS, Trace()), p, Trace())
    assert risk.quality == "cota_inferior"
    flags = {flag for position in risk.positions for flag in position.flags}
    assert {"parametro_ausente: k_atr", "parametro_ausente: s_min"} <= flags


def _reservation(ident: str, symbol: str, version: str, **changes) -> Reservation:
    values = {
        "reservation_id": ident,
        "kind": "entrada",
        "family": "tendencia",
        "strategy_version": version,
        "symbol": symbol,
        "direction": 1,
        "exposure": D("0.01"),
        "planned_risk": D("1"),
        "cash_reserved": D("0"),
        "expires_at": AT + timedelta(seconds=30),
    }
    values.update(changes)
    return Reservation(**values)


def test_uncovered_names_each_life_the_set_does_not_cover() -> None:
    snap = snapshot(
        (futures_instrument(), futures_instrument("ETHUSDTM", "2999.9", "3000"), spot_instrument()),
        futures_positions=(futures_position(strategy_version="v1"),),
        reservations=(
            _reservation("r-v1", "ETHUSDTM", "v1"),
            _reservation("r-caducada", "ETHUSDTM", "v1", expires_at=AT),
            _reservation("r-cierre", "XBTUSDTM", "v1", kind="cierre"),
            _reservation("r-spot", "ETH-USDT", "v1"),
        ),
    )
    only_v2 = params(t_max_seconds={"tendencia": {"v2": 3600}})
    assert only_v2.uncovered(snap) == (
        "posicion p-fut: sin t_max para tendencia v1",
        "reserva r-v1: sin t_max para tendencia v1",
    )
    assert params(t_max_seconds={"tendencia": {"v1": 3600}}).uncovered(snap) == ()
    without_spot = params(
        g_1m={"XBTUSDTM": D("0.002"), "ETHUSDTM": D("0.002")},
        t_max_seconds={"tendencia": {"v1": 3600}},
    )
    assert without_spot.uncovered(snap) == (
        "reserva r-spot: instrumento ETH-USDT fuera del conjunto",
    )
    held = snapshot((spot_instrument(),), spot_positions=(spot_position(),))
    assert without_spot.uncovered(held) == (
        "posicion p-spot: instrumento ETH-USDT fuera del conjunto",
    )


def test_the_horizon_index_round_trips_through_canonical_json() -> None:
    # F4E4-12: the (family, version) index is stored as maps nested by family and version
    p = params(t_max_seconds={"tendencia": {"v1": 3600, "v2": 7200}, "breakout": {"v1": 900}})
    text = canonicalize(p.model_dump())
    assert b'"t_max_seconds":{"breakout":{"v1":900},"tendencia":{"v1":3600,"v2":7200}}' in text
    back = RiskParameters.model_validate_json(text)
    assert back == p and back.fingerprint() == p.fingerprint()
    assert (back.t_max_for("tendencia", "v1"), back.t_max_for("tendencia", "v2")) == (3600, 7200)
    assert back.t_max_for("breakout", "v2") is None
    with pytest.raises(TypeError):
        back.t_max_seconds["tendencia"]["v3"] = 60  # type: ignore[index]


def _write_set(
    tmp_path: Path, p: RiskParameters, approved: list[dict[str, str]]
) -> tuple[Path, Path]:
    set_path = tmp_path / f"parametros_{p.version}.json"
    set_path.write_bytes(canonicalize(p.model_dump()))
    approved_path = tmp_path / "aprobados.json"
    approved_path.write_text(json.dumps({"aprobados": approved}), encoding="utf-8")
    return set_path, approved_path


def test_only_an_approved_canonical_set_loads(tmp_path: Path) -> None:
    p = params(t_max_seconds={"tendencia": {"v1": 3600, "v2": 7200}})
    entry = {"version": p.version, "huella": p.fingerprint(), "dictamen": "abc1234"}
    set_path, approved_path = _write_set(tmp_path, p, [entry])
    loaded = load_approved(set_path, approved_path)
    assert loaded == p and loaded.t_max_for("tendencia", "v2") == 7200
    for approved in (
        [],
        [{**entry, "huella": "0" * 64}],
        [{**entry, "version": "otra"}],
        [{**entry, "dictamen": ""}],
        [entry, entry],
    ):
        set_path, approved_path = _write_set(tmp_path, p, approved)
        with pytest.raises(NotApproved):
            load_approved(set_path, approved_path)
    set_path, approved_path = _write_set(tmp_path, p, [entry])
    set_path.write_bytes(set_path.read_bytes() + b"\n")
    with pytest.raises(NotApproved, match="canonical"):
        load_approved(set_path, approved_path)
    set_path.write_bytes(b'{"version": "v1"}')
    with pytest.raises(NotApproved, match="valid"):
        load_approved(set_path, approved_path)
    set_path, _ = _write_set(tmp_path, p, [entry])
    approved_path.write_text("[]", encoding="utf-8")
    with pytest.raises(NotApproved, match="unreadable"):
        load_approved(set_path, approved_path)


def test_every_approved_set_of_the_repository_is_the_one_of_its_calibration() -> None:
    """Each version of ``aprobados.json`` loads, and its record is the one that names it."""
    listing = Path("config/riesgo/aprobados.json")
    for entry in json.loads(listing.read_text(encoding="utf-8"))["aprobados"]:
        version = entry["version"]
        load_approved(Path(f"config/riesgo/parametros_{version}.json"), listing)
        record = Path(f"docs/informes/calibracion/registro_{version}.json").read_bytes()
        assert hashlib.sha256(record).hexdigest() == entry["huella_registro"]
        assert json.loads(record)["conjunto"]["huella"] == entry["huella"]


def test_every_set_of_the_repository_is_the_one_of_its_record() -> None:
    """Approved or not: the canonical bytes, and the fingerprint that its record names."""
    for path in sorted(Path("config/riesgo").glob("parametros_*.json")):
        params = RiskParameters.model_validate_json(path.read_bytes())
        assert path.name == f"parametros_{params.version}.json"
        assert canonicalize(params.model_dump()) == path.read_bytes()
        record = json.loads(
            Path(f"docs/informes/calibracion/registro_{params.version}.json").read_bytes()
        )
        assert record["conjunto"]["huella"] == params.fingerprint()


def _git(repository: Path, *arguments: str) -> str:
    executable = shutil.which("git")
    assert executable is not None, "the publication is a sequence of commits: it needs git"
    done = subprocess.run(
        [executable, "-C", str(repository), *arguments], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _commit(repository: Path, message: str) -> str:
    _git(repository, "add", "-A")
    _git(
        repository,
        "-c",
        "user.name=kbot",
        "-c",
        "user.email=k@example.invalid",
        "commit",
        "-qm",
        message,
    )
    return _git(repository, "rev-parse", "HEAD")


def test_publishing_the_set_keeps_the_version_it_measured(tmp_path: Path) -> None:
    """F4E4-17: T_max measured at a clean commit C; the set, its record and its approval
    committed (P); the strategy that runs at P signs with P, and its version for the risk finds
    T_max and sizes. A real change of the code (R) has none and is rejected; the position and
    the reservation opened at P keep theirs."""
    repo = tmp_path / "repositorio"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    (repo / "src" / "kbot").mkdir(parents=True)
    (repo / "src" / "kbot" / "estrategia.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname = 'kbot'\n", encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    measured = _commit(repo, "C")
    ficha = Trend().params.as_json()
    # what the calibration of C writes: T_max under the version for the risk of the family
    key = risk_version(code_identity(repo, measured), ficha)
    p = params(t_max_seconds={"tendencia": {key: 3600}})
    entry = {"version": p.version, "huella": p.fingerprint(), "dictamen": "abc1234"}
    (repo / "config" / "riesgo").mkdir(parents=True)
    set_path, approved_path = _write_set(repo / "config" / "riesgo", p, [entry])
    record = repo / "docs" / "informes" / "calibracion" / f"registro_{p.version}.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}\n", encoding="utf-8")
    published = _commit(repo, "P: el conjunto, su registro y su aprobación")
    assert published != measured
    loaded = load_approved(set_path, approved_path)
    running = risk_version_of(repo, strategy_version(published, ficha))
    assert running == key
    sized = _size(futures_instrument(), loaded, stop="59100", version=running)
    assert sized.quantity is not None and sized.quantity > 0
    # a real change of the code: another version for the risk, without T_max
    (repo / "src" / "kbot" / "estrategia.py").write_text("A = 2\n", encoding="utf-8")
    other = risk_version_of(repo, strategy_version(_commit(repo, "R"), ficha))
    assert other != key
    rejected = _size(futures_instrument(), loaded, stop="59100", version=other)
    assert (rejected.quantity, rejected.reason) == (
        None,
        f"parametro_ausente: t_max[tendencia {other}]",
    )
    # what was opened at P keeps its version and its horizon
    snap = snapshot(
        (futures_instrument(), futures_instrument("ETHUSDTM", "2999.9", "3000")),
        futures_positions=(futures_position(strategy_version=running),),
        reservations=(_reservation("r", "ETHUSDTM", running),),
    )
    assert loaded.uncovered(snap) == ()
    assert params(t_max_seconds={"tendencia": {other: 3600}}).uncovered(snap) == (
        f"posicion p-fut: sin t_max para tendencia {running}",
        f"reserva r: sin t_max para tendencia {running}",
    )
