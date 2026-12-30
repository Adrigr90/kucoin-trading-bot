"""The chain of a parameter set: its approval, its record and its capture (02 §7.5.9)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kbot.capa import parametros
from kbot.capa.captura import INDEX
from kbot.capa.parametros import Conjunto, Irrecuperable, PropuestaInvalida, propuesta, recuperado
from kbot.core.instancia import INSTANCE, INSTANCES
from kbot.core.jcs import canonicalize
from kbot.risk.params import RiskParameters
from tests.unit.capa.test_captura import BTC, XBT, capture, indexed
from tests.unit.risk.support import params

pytestmark = pytest.mark.regla("R13")

COMMIT = "a" * 40


def sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


class Carpeta:
    """The files of the configuration, whole; each test breaks one link."""

    def __init__(self, root: Path) -> None:
        self.params = params()
        self.set = root / f"parametros_{self.params.version}.json"
        self.approved = root / "aprobados.json"
        self.record = root / "registro.json"
        self.capture = root / "captura"
        self.capture.mkdir()
        self.files = capture()
        for name, body in self.files.items():
            (self.capture / name).write_bytes(body)
        self.set.write_bytes(canonicalize(self.params.model_dump()))
        self.write_record()

    def write_record(self, **changes: Any) -> None:
        """The record of the files as they are now, and its approval."""
        body = {
            "conjunto": {"huella": self.params.fingerprint()},
            "captura": {
                "indice": sha(self.files[INDEX]),
                "archivos": {n: {"sha256": sha(b)} for n, b in self.files.items() if n != INDEX},
            },
        }
        self.record.write_bytes(json.dumps(body | changes).encode())
        self.approve()

    def approve(self, **changes: Any) -> None:
        entry = {
            "version": self.params.version,
            "huella": self.params.fingerprint(),
            "huella_registro": sha(self.record.read_bytes()),
            "dictamen": COMMIT,
        } | changes
        entry = {k: v for k, v in entry.items() if v is not None}
        self.approved.write_text(json.dumps({"aprobados": [entry]}), encoding="utf-8")

    def propose(self) -> Conjunto:
        return propuesta(self.set, self.approved, self.record, self.capture)

    def recover(self) -> Conjunto:
        files = {p.name: p.read_bytes() for p in self.capture.iterdir()}
        return recuperado(self.set.read_bytes(), self.record.read_bytes(), files, self.approved)


@pytest.fixture
def carpeta(tmp_path: Path) -> Carpeta:
    return Carpeta(tmp_path)


def test_a_whole_chain_gives_the_calibrated_fees(carpeta: Carpeta) -> None:
    for found in (carpeta.propose(), carpeta.recover()):
        assert found.parametros == carpeta.params
        assert found.identidades == {BTC: "classA|1|1|0.001|0.001", XBT: "0.0006"}
        assert (found.commit, found.motivo) == (COMMIT, None)


def test_the_request_carries_every_byte(carpeta: Carpeta) -> None:
    sent = carpeta.propose().solicitud()
    assert sent["version"] == carpeta.params.version
    assert sent["body"].encode() == carpeta.set.read_bytes()
    assert sent["body_sha256"] == carpeta.params.fingerprint()
    assert sent["calibration"].encode() == carpeta.record.read_bytes()
    assert sent["calibration_sha256"] == sha(carpeta.record.read_bytes())
    assert sent["approved_commit"] == COMMIT
    assert {c["name"]: c["body"].encode() for c in sent["captures"]} == carpeta.files
    assert all(c["body_sha256"] == sha(c["body"].encode()) for c in sent["captures"])


def _record_of_another_set(c: Carpeta) -> None:
    c.write_record(conjunto={"huella": "0" * 64})


def _record_without_form(c: Carpeta) -> None:
    c.write_record(captura=None)


def _changed_record(c: Carpeta) -> None:
    c.record.write_bytes(c.record.read_bytes() + b"\n")


def _changed_file(c: Carpeta) -> None:
    name = "todos_los_tickers.json"
    (c.capture / name).write_bytes(c.files[name] + b" ")


def _missing_file(c: Carpeta) -> None:
    (c.capture / "instrumento_spot_BTC-USDT.json").unlink()


def _another_file(c: Carpeta) -> None:
    (c.capture / "otro.json").write_bytes(b"{}")


def _newer_capture(c: Carpeta) -> None:
    """A whole capture, but not the calibrated one."""
    newer = capture(tickers=[])
    for name, body in newer.items():
        (c.capture / name).write_bytes(body)


def _unreadable_capture(c: Carpeta) -> None:
    c.files = indexed({"nada.json": b"{}"})
    for path in c.capture.iterdir():
        path.unlink()
    for name, body in c.files.items():
        (c.capture / name).write_bytes(body)
    c.write_record()


BROKEN: list[Callable[[Carpeta], None]] = [
    lambda c: c.approve(huella_registro=None),
    lambda c: c.approve(huella_registro="0" * 64),
    _record_of_another_set,
    _record_without_form,
    _changed_record,
    _changed_file,
    _missing_file,
    _another_file,
    _newer_capture,
    _unreadable_capture,
]


@pytest.mark.parametrize("break_it", BROKEN)
def test_a_broken_chain_is_no_proposal_and_leaves_the_set_in_force_without_fees(
    carpeta: Carpeta, break_it: Callable[[Carpeta], None]
) -> None:
    break_it(carpeta)
    with pytest.raises(PropuestaInvalida):
        carpeta.propose()
    found = carpeta.recover()
    assert found.parametros == carpeta.params
    assert found.identidades is None and found.motivo


def _not_approved(c: Carpeta) -> None:
    c.approve(huella="0" * 64)


def _no_list(c: Carpeta) -> None:
    c.approved.unlink()


def _changed_set(c: Carpeta) -> None:
    c.set.write_bytes(c.set.read_bytes() + b" ")


@pytest.mark.parametrize("break_it", [_not_approved, _no_list, _changed_set])
def test_without_an_approved_set_there_are_no_parameters(
    carpeta: Carpeta, break_it: Callable[[Carpeta], None]
) -> None:
    break_it(carpeta)
    with pytest.raises(PropuestaInvalida):
        carpeta.propose()
    with pytest.raises(Irrecuperable):
        carpeta.recover()


def test_a_file_that_the_base_cannot_keep_is_no_proposal(carpeta: Carpeta) -> None:
    """One that nobody reads, but which the record names: PostgreSQL has no null character."""
    for body, refused in ((b"nada", False), (b"na\0da", True)):
        carpeta.files["aparte.txt"] = body
        (carpeta.capture / "aparte.txt").write_bytes(body)
        carpeta.write_record()
        if refused:
            with pytest.raises(PropuestaInvalida, match="nulo"):
                carpeta.propose()
        else:
            assert carpeta.propose().captura["aparte.txt"] == body


def test_a_proposal_needs_what_the_base_can_keep(carpeta: Carpeta) -> None:
    carpeta.approve(dictamen="abc1234")  # not a whole commit
    with pytest.raises(PropuestaInvalida, match="commit"):
        carpeta.propose()
    for path in (carpeta.set, carpeta.record):
        body = path.read_bytes()
        path.unlink()
        with pytest.raises(PropuestaInvalida):
            carpeta.propose()
        path.write_bytes(body)


@pytest.mark.regla("KS6")
def test_a_set_of_another_exchange_is_not_one_of_here(
    carpeta: Carpeta, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Approved, whole and with its captures: it is of the other one, and that is enough."""
    other = next(i for i in INSTANCES.values() if i.name != INSTANCE.name)
    monkeypatch.setattr(parametros, "INSTANCE", other)
    with pytest.raises(PropuestaInvalida):
        carpeta.propose()
    with pytest.raises(Irrecuperable):
        carpeta.recover()


@pytest.mark.regla("KS6")
def test_a_set_says_whose_it_is_unless_it_is_kucoins() -> None:
    """KuCoin's keep the text and the fingerprint with which they were approved."""
    kucoin, kraken = params(exchange="kucoin"), params(exchange="kraken")
    assert "exchange" not in kucoin.model_dump()
    assert kraken.model_dump().get("exchange") == "kraken"
    assert kucoin.fingerprint() != kraken.fingerprint()
    for found in (kucoin, kraken):
        assert RiskParameters.model_validate(found.model_dump()) == found
