"""What is told, and when (``02`` §13.3.3). Without I/O nor clock.

**Conditions** are things that are right or wrong, and each reading says which ones are wrong. One
is told once it has been wrong for long enough, and then once more when it is over. **Facts**
happen once. The critical ones are all told; of the others, the first of its kind, and the rest
together every half an hour.

**What is told is in the state too**, in ``salida``, until it is in the mailbox: both are saved in
one write, and so a cut neither loses a notice nor changes its name.

**Not knowing is not being right, and not being wrong either.** Of a source that did not answer,
and of a unit that is in the middle of something, what was known stays as it was, and nothing is
told of it until it is seen again."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, cast

from kbot.avisos.buzon import NIVELES, Aviso, Nivel
from kbot.core.clock import from_rfc3339, to_rfc3339

# Two readings in a row: there is one each minute, and the timer is not exact.
SEGUIDAS: Final = timedelta(seconds=50)
CALLA: Final = timedelta(minutes=30)  # between two «wrong» of one thing, or two of a kind of facts
SIN_LEER: Final = timedelta(minutes=3)  # of a source that does not answer
MARCAS: Final[Mapping[str, str]] = {"critica": "🔴", "aviso": "🟡", "informativa": "🔵"}
BIEN: Final = "🟢"


@dataclass(frozen=True, slots=True)
class Condicion:
    clave: str
    nivel: Nivel
    mal: str  # what is told while it is wrong
    bien: str  # what is told when it is over
    plazo: timedelta = SEGUIDAS
    desde: datetime | None = None  # if its source knows it


@dataclass(frozen=True, slots=True)
class Hecho:
    clave: str
    tipo: str
    nivel: Nivel
    at: datetime
    texto: str


@dataclass(frozen=True, slots=True)
class Vista:
    """What a source saw: what is wrong, of what it cannot tell now, and what happened."""

    fuente: str
    malas: tuple[Condicion, ...] = ()
    inciertas: frozenset[str] = frozenset()
    hechos: tuple[Hecho, ...] = ()


@dataclass(slots=True)
class Tema:
    """A condition since it was first wrong, until nothing more is to be told of it."""

    fuente: str
    nivel: Nivel
    texto: str
    bien: str
    plazo: timedelta
    desde: datetime  # since when it is as ``mal`` says, which its source may know
    visto: datetime  # when that was first seen here
    mal: bool = True
    dicho: bool = False  # that it is wrong was told, and that it is over, not yet
    ultimo: datetime | None = None  # when that it was wrong was last told


@dataclass(slots=True)
class Grupo:
    """The facts of one kind, not critical, that wait to be told together."""

    primero: Hecho | None = None
    cuantos: int = 0
    hasta: datetime | None = None
    ultimo: datetime | None = None  # when one of them was last told


@dataclass(slots=True)
class Estado:
    temas: dict[str, Tema] = field(default_factory=dict)
    grupos: dict[str, Grupo] = field(default_factory=dict)
    salida: list[Aviso] = field(default_factory=list)  # told, and maybe not in the mailbox yet
    memoria: dict[str, Any] = field(default_factory=dict)  # of each source, its own


class EstadoIlegible(ValueError):
    """What was saved is not a state."""


def cuenta(
    estado: Estado, vistas: Iterable[Vista], ahora: datetime, hora: Callable[[datetime], str]
) -> list[Aviso]:
    """Puts in the state what the sources that answered have seen, and gives what is to be told
    now, which the state takes as told. A source that is not among them changes nothing."""
    _sin_futuro(estado, ahora)
    avisos: list[Aviso] = []
    seen: set[str] = set()
    for vista in vistas:
        seen |= _condiciones(estado.temas, vista, ahora)
        for hecho in vista.hechos:
            if hecho.nivel == "critica":
                avisos.append(_aviso_de(hecho, hora))
            else:
                _agrupa(estado.grupos.setdefault(hecho.tipo, Grupo()), hecho)
    for clave, tema in sorted(estado.temas.items()):
        said = _toca(clave, tema, ahora, hora) if clave in seen else None
        if said is not None:
            avisos.append(said)
        elif not tema.mal and not tema.dicho and not _calla(tema.ultimo, ahora):
            del estado.temas[clave]  # right, with nothing to tell, and free to be told again
    for tipo, grupo in sorted(estado.grupos.items()):
        if _calla(grupo.ultimo, ahora):
            continue
        if grupo.primero is None:
            del estado.grupos[tipo]
            continue
        avisos.append(_aviso_de(grupo.primero, hora, grupo))
        estado.grupos[tipo] = Grupo(ultimo=ahora)
    return avisos


def _calla(ultimo: datetime | None, ahora: datetime) -> bool:
    return ultimo is not None and ahora - ultimo < CALLA


def _condiciones(temas: dict[str, Tema], vista: Vista, ahora: datetime) -> set[str]:
    """Those whose state this source knows now."""
    malas = {c.clave: c for c in vista.malas}
    known_now = set(malas)
    for clave, c in malas.items():
        desde = ahora if c.desde is None else min(c.desde, ahora)
        known = temas.get(clave)
        if known is None:
            temas[clave] = Tema(vista.fuente, c.nivel, c.mal, c.bien, c.plazo, desde, ahora)
            continue
        if not known.mal:
            known.mal, known.desde, known.visto = True, desde, ahora
        known.nivel, known.texto, known.bien, known.plazo = c.nivel, c.mal, c.bien, c.plazo
    for clave, tema in temas.items():
        if tema.fuente != vista.fuente or clave in malas or clave in vista.inciertas:
            continue
        known_now.add(clave)
        if tema.mal:
            tema.mal, tema.desde, tema.visto = False, ahora, ahora
    return known_now


def _toca(clave: str, tema: Tema, ahora: datetime, hora: Callable[[datetime], str]) -> Aviso | None:
    """What is to be told of a condition now, if anything. The name goes by when it was first
    seen here, which no reading changes."""
    lleva, name = ahora - tema.visto, f"{clave}:{to_rfc3339(tema.visto)}"
    since = f"Desde: {hora(tema.desde)}"
    if tema.mal and not tema.dicho and lleva >= tema.plazo and not _calla(tema.ultimo, ahora):
        tema.dicho, tema.ultimo = True, ahora
        texto = f"{MARCAS[tema.nivel]} {tema.texto}\n\n{since}"
        return Aviso(f"mal:{name}", tema.nivel, tema.visto, texto)
    if not tema.mal and tema.dicho and lleva >= SEGUIDAS:
        tema.dicho = False
        texto = f"{BIEN} {tema.bien}\n\n{since}"
        return Aviso(f"bien:{name}", "informativa", tema.visto, texto)
    return None


def _agrupa(grupo: Grupo, hecho: Hecho) -> None:
    grupo.primero = grupo.primero or hecho
    grupo.cuantos += 1
    grupo.hasta = hecho.at


def _aviso_de(hecho: Hecho, hora: Callable[[datetime], str], grupo: Grupo | None = None) -> Aviso:
    """A fact, and how many more of its kind came after it."""
    texto = f"{MARCAS[hecho.nivel]} {hecho.texto}\n\n{hora(hecho.at)}"
    if grupo is not None and grupo.cuantos > 1 and grupo.hasta is not None:
        mas = grupo.cuantos - 1
        texto += f"\nY {mas} más del mismo tipo después; el último, {hora(grupo.hasta)}."
    return Aviso(f"hecho:{hecho.clave}", hecho.nivel, hecho.at, texto)


def _sin_futuro(estado: Estado, ahora: datetime) -> None:
    """A clock that went back would leave the waits without an end."""
    for tema in estado.temas.values():
        tema.desde, tema.visto = min(tema.desde, ahora), min(tema.visto, ahora)
        tema.ultimo = None if tema.ultimo is None else min(tema.ultimo, ahora)
    for grupo in estado.grupos.values():
        grupo.ultimo = None if grupo.ultimo is None else min(grupo.ultimo, ahora)


# -- the file ------------------------------------------------------------------------------------


def _at(at: datetime | None) -> str | None:
    return None if at is None else to_rfc3339(at)


def _de_at(said: str | None) -> datetime | None:
    return None if said is None else from_rfc3339(said)


def _hecho(h: Hecho) -> dict[str, Any]:
    return {"clave": h.clave, "tipo": h.tipo, "nivel": h.nivel, "at": _at(h.at), "texto": h.texto}


def _de_hecho(said: Mapping[str, Any]) -> Hecho:
    return Hecho(
        str(said["clave"]), str(said["tipo"]), _nivel(said), from_rfc3339(said["at"]),
        str(said["texto"]),
    )  # fmt: skip


def _nivel(said: Mapping[str, Any]) -> Nivel:
    if said["nivel"] not in NIVELES:
        raise EstadoIlegible(f"nivel {said['nivel']!r}")
    return cast(Nivel, said["nivel"])


def escrito(estado: Estado) -> dict[str, Any]:
    """The state, as JSON takes it."""
    return {
        "version": 1,
        "temas": {
            clave: {
                "fuente": t.fuente, "nivel": t.nivel, "texto": t.texto, "bien": t.bien,
                "plazo_s": t.plazo.total_seconds(), "desde": _at(t.desde),
                "visto": _at(t.visto), "mal": t.mal, "dicho": t.dicho, "ultimo": _at(t.ultimo),
            }
            for clave, t in estado.temas.items()
        },
        "grupos": {
            tipo: {
                "primero": None if g.primero is None else _hecho(g.primero),
                "cuantos": g.cuantos, "hasta": _at(g.hasta), "ultimo": _at(g.ultimo),
            }
            for tipo, g in estado.grupos.items()
        },
        "salida": [json.loads(aviso.datos()) for aviso in estado.salida],
        "memoria": estado.memoria,
    }  # fmt: skip


def leido(said: Any) -> Estado:
    """The state of a file, or ``EstadoIlegible``."""
    try:
        if said["version"] != 1 or not isinstance(said["memoria"], dict):
            raise EstadoIlegible("no es de esta versión")
        temas = {
            str(clave): Tema(
                str(t["fuente"]), _nivel(t), str(t["texto"]), str(t["bien"]),
                timedelta(seconds=float(t["plazo_s"])), from_rfc3339(t["desde"]),
                from_rfc3339(t["visto"]), bool(t["mal"]), bool(t["dicho"]), _de_at(t["ultimo"]),
            )
            for clave, t in said["temas"].items()
        }  # fmt: skip
        grupos = {
            str(tipo): Grupo(
                None if g["primero"] is None else _de_hecho(g["primero"]), int(g["cuantos"]),
                _de_at(g["hasta"]), _de_at(g["ultimo"]),
            )
            for tipo, g in said["grupos"].items()
        }  # fmt: skip
        salida = [Aviso.de(json.dumps(one).encode()) for one in said["salida"]]
        return Estado(temas, grupos, salida, said["memoria"])
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError) as error:
        raise EstadoIlegible(f"{type(error).__name__}: {error}") from error


__all__ = ["CALLA", "SEGUIDAS", "SIN_LEER", "Condicion", "Estado", "EstadoIlegible", "Hecho",
           "Tema", "Vista", "cuenta", "escrito", "leido"]  # fmt: skip
