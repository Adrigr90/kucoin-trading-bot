"""The parameter set of an account and its calibrated fees (``02`` §7.5.9, F5E5-11 and F5E5-12).

**The set in force is in the base,** with the bytes of the record of its calibration and of the
files of its capture of the fees: ``vigente`` reads it from there and never from the files of the
configuration. ``propuesta`` reads the set that the configuration names, which only becomes the
one in force with an evaluation that records it.

**The chain:** ``aprobados.json`` of the installed code lists the set and names the fingerprint
of its record; the record names the set and each file of the capture. The two uses judge it
differently:

* **A proposal** with any link broken is not one (``PropuestaInvalida``): the set in force stays.
* **The set in force** governs the open lives as long as it is valid and still approved. If only
  the rest of the chain fails, it has no calibrated fee for any pair (``identidades`` is ``None``,
  with its reason): no entries, and a critical alert. If the set itself does not validate, or is
  no longer approved, there are no parameters (``Irrecuperable``): never a default set."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import psycopg

from kbot.capa.captura import INDEX, CapturaNoValida, Par, identidades
from kbot.core.instancia import INSTANCE
from kbot.risk.params import Approval, NotApproved, RiskParameters, approved_set

COMMIT: Final = re.compile(r"[0-9a-f]{40}")


class PropuestaInvalida(Exception):
    """The set of the configuration cannot be adopted: the one in force stays."""


class Irrecuperable(Exception):
    """The set in force does not validate or is no longer approved: there are no parameters."""


class _CadenaRota(Exception):
    """The record or the capture is not the one of the approved set."""


@dataclass(frozen=True)
class Conjunto:
    """A set and what proves its calibrated fees; the bodies, byte by byte."""

    parametros: RiskParameters
    cuerpo: bytes
    commit: str
    registro: bytes
    captura: Mapping[str, bytes] = field(repr=False)
    identidades: Mapping[Par, str] | None
    motivo: str | None = None  # why there are no calibrated fees

    def solicitud(self) -> dict[str, Any]:
        """The ``parameter_set`` of the request of the evaluation that adopts it."""
        return {
            "version": self.parametros.version,
            "body": self.cuerpo.decode("utf-8"),
            "body_sha256": _sha256(self.cuerpo),
            "approved_commit": self.commit,
            "calibration": self.registro.decode("utf-8"),
            "calibration_sha256": _sha256(self.registro),
            "captures": [
                {"name": name, "body": body.decode("utf-8"), "body_sha256": _sha256(body)}
                for name, body in sorted(self.captura.items())
            ],
        }


def _sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _calibradas(
    params: RiskParameters, approval: Approval, record: bytes, files: Mapping[str, bytes]
) -> dict[Par, str]:
    """The fee identities of the capture, if every link of the chain holds."""
    if approval.record_sha256 is None:
        raise _CadenaRota("la aprobación no nombra su registro")
    if _sha256(record) != approval.record_sha256:
        raise _CadenaRota("el registro no es el de su aprobación")
    try:
        body = json.loads(record.decode("utf-8"))
        named_set = body["conjunto"]["huella"]
        named = {INDEX: body["captura"]["indice"]} | {
            name: entry["sha256"] for name, entry in body["captura"]["archivos"].items()
        }
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise _CadenaRota(f"el registro no tiene su forma: {error!r}") from error
    if named_set != params.fingerprint():
        raise _CadenaRota("el registro es de otro conjunto")
    if named != {name: _sha256(content) for name, content in files.items()}:
        raise _CadenaRota("los archivos de la captura no son los del registro")
    try:
        return identidades(files)
    except CapturaNoValida as error:
        raise _CadenaRota(f"la captura no se lee: {error}") from error


def _de_la_plaza(cuerpo: bytes, lista: bytes) -> tuple[RiskParameters, Approval]:
    """An approved set of the exchange of this installation (KS6); its base takes no other."""
    params, approval = approved_set(cuerpo, lista)
    if params.exchange != INSTANCE.name:
        raise NotApproved(f"it is of {params.exchange}, and not of {INSTANCE.name}")
    return params, approval


def propuesta(conjunto: Path, aprobados: Path, registro: Path, captura: Path) -> Conjunto:
    """The set that the configuration names, whole, or ``PropuestaInvalida``."""
    try:
        cuerpo, lista, record = (p.read_bytes() for p in (conjunto, aprobados, registro))
        files = {p.name: p.read_bytes() for p in sorted(captura.iterdir()) if p.is_file()}
        params, approval = _de_la_plaza(cuerpo, lista)
        if not COMMIT.fullmatch(approval.commit):
            raise _CadenaRota("el dictamen no es un commit entero")
        found = _calibradas(params, approval, record, files)
        for body in (record, *files.values()):  # the base keeps them as text
            if "\0" in body.decode("utf-8"):
                raise _CadenaRota("un archivo tiene un carácter nulo")
    except (OSError, UnicodeDecodeError, NotApproved, _CadenaRota) as error:
        raise PropuestaInvalida(f"{conjunto.name}: {error}") from error
    return Conjunto(params, cuerpo, approval.commit, record, files, found)


VIGENTE: Final = """
SELECT s.seq, s.body, s.calibration
FROM trading.parameter_sets s
WHERE s.paper_account_id = %s
ORDER BY s.seq DESC
LIMIT 1
"""
CAPTURAS: Final = """
SELECT c.name, c.body
FROM trading.parameter_captures c
WHERE c.paper_account_id = %s AND c.seq = %s
"""


def vigente(conn: psycopg.Connection, cuenta: int, aprobados: Path) -> Conjunto | None:
    """The set in force of the account, only from the base; ``None`` if it never had one.

    The only thing that does not come from the base is the list of approvals, the one of the
    installed code. Without it, or without the set in it, ``Irrecuperable``."""
    row = conn.execute(VIGENTE, (cuenta,)).fetchone()
    if row is None:
        return None
    seq, body, calibration = row
    files = {
        name: text.encode("utf-8")
        for name, text in conn.execute(CAPTURAS, (cuenta, seq)).fetchall()
    }
    return recuperado(body.encode("utf-8"), calibration.encode("utf-8"), files, aprobados)


def recuperado(
    cuerpo: bytes, registro: bytes, captura: Mapping[str, bytes], aprobados: Path
) -> Conjunto:
    """The set of those bytes, as the base kept them."""
    try:
        params, approval = _de_la_plaza(cuerpo, aprobados.read_bytes())
    except (OSError, NotApproved) as error:
        raise Irrecuperable(str(error)) from error
    found: Mapping[Par, str] | None = None
    reason = None
    try:
        found = _calibradas(params, approval, registro, captura)
    except _CadenaRota as error:
        reason = str(error)
    return Conjunto(params, cuerpo, approval.commit, registro, captura, found, reason)
