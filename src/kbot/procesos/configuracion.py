"""The configuration of the processes (``02`` §7.7.4): the set of parameters that it proposes, the
times of the bridge and those of the simulator, in one file of the installed code.

**Nothing has a default value.** A file without one of them, or with something else, starts no
process. The times are provisional conventions (§7.7.10): a new value is a new version, with its
review. The account is not here: it is the argument of each service."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kbot.capa import puente
from kbot.capa.caso import Modelo
from kbot.capa.parametros import Conjunto, PropuestaInvalida, propuesta
from kbot.core.instancia import INSTANCE
from kbot.limits import DmParseError, RiskLimits, parse_dm_limits
from kbot.puente.calendario import Calendario, CalendarioError
from kbot.strategies.breakout import Breakout
from kbot.strategies.ficha import Ficha
from kbot.strategies.mean_reversion import MeanReversion
from kbot.strategies.trend import Trend
from kbot.strategies.version import NoVersion, repository_commit, risk_version_of

MS: Final = timedelta(milliseconds=1)
ARCHIVO: Final = Path(f"config/procesos{INSTANCE.suffix}.json")  # of this installation
LIMITES: Final = "docs/especificacion/01_Documento_Maestro.md"  # the limits of the installed code
Texto = Annotated[str, Field(min_length=1)]
# No time of these is longer than an hour, and no count needs more than nine digits: beyond them a
# number is a mistake, and some cannot even be represented (F5E6A-04).
HORA_MS: Final = 3_600_000
Milisegundos = Annotated[int, Field(ge=0, le=HORA_MS)]
Duracion = Annotated[int, Field(gt=0, le=HORA_MS)]
Cuantos = Annotated[int, Field(gt=0, lt=10**9)]


class ConfiguracionInvalida(Exception):
    """No process starts with it."""


class _Bloque(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class _Riesgo(_Bloque):
    conjunto: Texto
    aprobados: Texto
    registro: Texto
    captura: Texto


class _Puente(_Bloque):
    cadencia_ms: Duracion
    margen_ms: Milisegundos
    tolerancia_ms: Milisegundos
    admision_ms: Milisegundos


class _Simulador(_Bloque):
    L_ms: Milisegundos
    V_ms: Duracion
    lambda_ms: Milisegundos
    c_ms: Milisegundos
    delta_ms: Milisegundos
    ejecucion_ms: Duracion
    b_ramas: Cuantos
    b_trabajo: Cuantos


class _Archivo(_Bloque):
    version: Texto
    riesgo: _Riesgo
    puente: _Puente
    simulador: _Simulador


@dataclass(frozen=True)
class Configuracion:
    version: str
    limites: RiskLimits
    aprobados: Path
    propuesta: Conjunto | None
    propuesta_invalida: str | None  # or why there is none: the set in force goes on
    calendario: Calendario
    modelo: Modelo
    latencia: timedelta  # lambda
    fichas: Mapping[tuple[str, str], Ficha]
    version_riesgo: Callable[[str, str], str | None]

    def puente(self, cuenta: int, run_id: str) -> puente.Servicio:
        return puente.Servicio(
            cuenta=cuenta,
            run_id=run_id,
            fichas=self.fichas,
            version=self.version_riesgo,
            calendario=self.calendario,
            L=self.modelo.L,
            V=self.modelo.V,
        )


def versiones(repositorio: Path) -> Callable[[str, str], str | None]:
    """The version for the risk (§6.11.12) of a commit and a hash. One that is not known is asked
    again: only what a commit has cannot change."""
    known: dict[str, str] = {}

    def version(commit: str, digest: str) -> str | None:
        name = f"{commit}+{digest}"
        if name not in known:
            try:
                known[name] = risk_version_of(repositorio, name)
            except (NoVersion, ValueError):
                return None
        return known[name]

    return version


def leer(archivo: Path, repositorio: Path) -> Configuracion:
    """What ``archivo`` says; its paths, if they are relative, from ``repositorio``."""
    try:
        said = _Archivo.model_validate_json(archivo.read_bytes())
        times, bridge = said.simulador, said.puente
        calendar = Calendario(
            cadencia=bridge.cadencia_ms * MS,
            margen=bridge.margen_ms * MS,
            tolerancia=bridge.tolerancia_ms * MS,
            admision=bridge.admision_ms * MS,
        )
        model = Modelo(
            L=times.L_ms * MS,
            V=times.V_ms * MS,
            c=times.c_ms * MS,
            delta=times.delta_ms * MS,
            ejecucion=times.ejecucion_ms * MS,
            b_ramas=times.b_ramas,
            b_trabajo=times.b_trabajo,
        )
        bounds = model.tiempos(times.lambda_ms * MS).tau_ejec
        limits = parse_dm_limits((repositorio / LIMITES).read_text(encoding="utf-8"))
    except (OSError, ValidationError, CalendarioError, DmParseError, ValueError) as error:
        raise ConfiguracionInvalida(f"{archivo}: {error}") from error
    files = said.riesgo
    approved = repositorio / files.aprobados
    given, reason = None, None
    try:
        given = propuesta(
            repositorio / files.conjunto,
            approved,
            repositorio / files.registro,
            repositorio / files.captura,
        )
    except PropuestaInvalida as error:
        reason = str(error)
    if given is not None and bounds != timedelta(seconds=given.parametros.tau_exec_seconds):
        raise ConfiguracionInvalida(f"{archivo}: its times do not give the tau_exec of the set")
    cards = (Trend(), Breakout(), MeanReversion())  # approved by the owner on 20 November 2026
    return Configuracion(
        version=said.version,
        limites=limits,
        aprobados=approved,
        propuesta=given,
        propuesta_invalida=reason,
        calendario=calendar,
        modelo=model,
        latencia=times.lambda_ms * MS,
        fichas={(card.family, card.params_hash()): card for card in cards},
        version_riesgo=versiones(repositorio),
    )


def reparos(said: Configuracion, commit: str) -> list[str]:
    """Why no account can begin with the code of ``commit`` (§7.8.8, the first phase). Without a
    set there is no evaluation; without the capture of the fees, or with the ``T_max`` of another
    code, every entry is refused. A family that has none in the set had too few operations to
    measure it (§6.11.6), and is told by ``main``."""
    if said.propuesta is None:
        return [f"el conjunto no vale: {said.propuesta_invalida}"]
    found = []
    if said.propuesta.identidades is None:
        found.append("no está la captura con la que se calibró: ningún par tiene su comisión")
    params = said.propuesta.parametros
    for family, digest in said.fichas:
        version = said.version_riesgo(commit, digest)
        if family in params.t_max_seconds and params.t_max_for(family, version) is None:
            found.append(f"{family}: el T_max del conjunto es de otro código, y no de {version}")
    return found


def main(argv: Sequence[str] | None = None) -> int:
    """0 if an account can begin with the code of the repository, and 2 if it cannot."""
    parser = argparse.ArgumentParser(
        prog="python -m kbot.procesos.configuracion",
        description="si el código y el conjunto de parámetros valen para abrir una cuenta",
    )
    parser.add_argument("--repositorio", type=Path, default=Path())
    root = parser.parse_args(argv).repositorio
    try:
        said = leer(root / ARCHIVO, root)
        found = reparos(said, repository_commit(root))
    except (ConfiguracionInvalida, NoVersion) as error:
        found = [str(error)]
    for line in found:
        print(line)
    if not found and said.propuesta is not None:
        params = said.propuesta.parametros
        print(f"el conjunto {params.version} vale para este código")
        for family in sorted({f for f, _ in said.fichas} - params.t_max_seconds.keys()):
            print(f"  {family}: sin T_max; sus entradas en Futures se rechazan")
    return 2 if found else 0


__all__ = ["Configuracion", "ConfiguracionInvalida", "leer", "main", "reparos", "versiones"]


if __name__ == "__main__":
    sys.exit(main())
