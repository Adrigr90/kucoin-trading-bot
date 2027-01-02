"""The two accounts, made again from the start with one order (``02`` §12.9.6 and §12.9.8).

    python -m kbot.sombra.rehace --capturas DIR --decisiones DIR --salida DIR [--hasta INSTANTE]

What was captured, what the reader decided and what is declared by hand come in; the book of each
account, what was decided and why, and the figures come out. **The same files give the same bytes,**
in whatever order they came: there is no state, and nothing says when it was made. Without
``--hasta`` it goes as far as the reader has decided."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from kbot.sombra import congelado, juicio
from kbot.sombra.captura import CON_FECHA, FUTUROS
from kbot.sombra.cuenta import CERO, CONTEXTO, Cuenta, Entre, en_texto
from kbot.sombra.decisiones import lee
from kbot.sombra.informe import informe
from kbot.sombra.reglas import CARTERA, RAIZ
from kbot.sombra.sigue import DIA, FINAL, Balance, Declarado, Seguidor, a_las, minutos_de
from kbot.sombra.toma import DIARIA, Toma, numero, tomas

DECLARADO: Final = RAIZ / "config" / "sombra" / "declaraciones.json"
COMISIONES: Final = f"{FUTUROS}/derivatives/api/v3/feeschedules"


class NoSeDeclaraAsi(Exception):
    """What was written by hand is not understood, and it does not go unnoticed."""


def declarado(ruta: Path = DECLARADO) -> Declarado:
    """The official deliveries and the sixth stop, each with its source and its day."""
    try:
        dicho = json.loads(ruta.read_bytes())
        if dicho.keys() != {"entregas", "parada_6"}:
            raise NoSeDeclaraAsi(f"campos de más o de menos: {sorted(dicho)}")
        entregas = {}
        for contrato, x in dicho["entregas"].items():
            precio = numero(x["precio"]) if isinstance(x["precio"], str) else None
            if not CON_FECHA.fullmatch(contrato) or precio is None or precio <= 0:
                raise NoSeDeclaraAsi(f"la entrega de {contrato}")
            _con_su_fuente(x, {"precio", "fuente", "escrito"})
            entregas[contrato] = precio
        sexta = dicho["parada_6"]
        if sexta is not None:
            _con_su_fuente(sexta, {"desde", "que", "fuente", "escrito"})
            sexta = (date.fromisoformat(sexta["desde"]), str(sexta["que"]))
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise NoSeDeclaraAsi(f"{ruta.name}: {type(error).__name__}") from None
    return Declarado(entregas, sexta)


def _con_su_fuente(x: Mapping[str, Any], campos: set[str]) -> None:
    fuente = urlsplit(x["fuente"])
    date.fromisoformat(x["escrito"])
    if x.keys() != campos or fuente.scheme != "https" or not fuente.hostname:
        raise NoSeDeclaraAsi(f"sin su fuente, o con otros campos: {sorted(x)}")


@dataclass
class Hecho:
    """A whole run."""

    seguidor: Seguidor
    version: str
    hasta: datetime | None
    tomas: dict[str, list[Any]] = field(default_factory=dict)  # how many, the first, the last
    comisiones: list[tuple[datetime, str]] = field(default_factory=list)  # each change

    def ve(self, toma: Toma) -> None:
        """What is told of the tomas themselves."""
        suyas = self.tomas.setdefault(toma.clase, [0, toma.de, toma.de])
        suyas[0], suyas[2] = suyas[0] + 1, toma.de
        tabla = toma.respuestas.get(COMISIONES)
        if tabla is not None:
            huella = hashlib.sha256(
                json.dumps(tabla.dicho, sort_keys=True, default=str).encode()
            ).hexdigest()
            if not self.comisiones or self.comisiones[-1][1] != huella:
                self.comisiones.append((toma.de, huella))


def rehace(
    capturas: Path,
    decisiones: Path,
    dicho: Declarado,
    version: str,
    arranque: date,
    hasta: datetime | None = None,
) -> Hecho:
    with localcontext(CONTEXTO):
        dice = lee(decisiones, version)
        if hasta is None:
            # The last copy may have a daily toma that the reader had not looked at yet.
            ultimo = max(dice.dias, default=arranque - DIA)
            if ultimo < FINAL - DIA:
                hasta = a_las(ultimo + DIA) + DIARIA
        hecho = Hecho(Seguidor(arranque, dice, minutos_de(capturas, hasta), dicho), version, hasta)
        for toma in tomas(capturas, hasta=hasta):
            hecho.ve(toma)
            hecho.seguidor.mira(toma)
        hecho.seguidor.acaba(hasta)
    return hecho


# The figures.


def _puntos(b: Balance, *, con_demora: bool) -> Entre | None:
    """The excess, in points a year."""
    gasto = b.exceso
    if con_demora:
        if b.demora is None:
            return None
        gasto += b.demora
    x = gasto.por(b.k)
    return None if x is None else Entre(100 * x.centro, 100 * x.menor, 100 * x.mayor)


def _balance(b: Balance) -> dict[str, Any]:
    return {
        "hasta": b.hasta, "valor": b.valor, "exceso": b.exceso, "k": b.k, "demora": b.demora,
        "puntos": _puntos(b, con_demora=False), "puntos_con_demora": _puntos(b, con_demora=True),
        "acotan": b.acotan,
    }  # fmt: skip


DE_UN_MERCADO: Final = ("a_medio", "distancia", "comision", "estudio")


def _mercados(c: Cuenta) -> dict[str, Any]:
    """What was traded in each one, and what it has cost."""
    salida: dict[str, Any] = {}
    for x in c.operaciones:
        suyo = salida.setdefault(x.mercado, {"operaciones": 0} | dict.fromkeys(DE_UN_MERCADO, CERO))
        suyo["operaciones"] += 1
        for campo in DE_UN_MERCADO:
            suyo[campo] += getattr(x.coste, campo).centro
    return dict(sorted(salida.items()))


def _lo_mas_cerca(c: Cuenta) -> dict[str, Decimal | None]:
    """Of the highest hourly value, what there was left at the worst; and how many times what had
    to be maintained was there."""
    mayor, caida, holgura = Decimal(c.libro[0]["capital"]), None, None
    for x in c.libro:
        if x["que"] != "valora":
            continue
        if x["valor"] is not None:
            vale = Decimal(x["valor"]["centro"])
            if x["en_punto"]:
                mayor = max(mayor, vale)
            caida = vale / mayor if caida is None else min(caida, vale / mayor)
        if x["garantia"] is not None and Decimal(x["mantener"]):
            veces = Decimal(x["garantia"]["centro"]) / Decimal(x["mantener"])
            holgura = veces if holgura is None else min(holgura, veces)
    return {"valor": caida, "garantia": holgura}


def _a_las_cero(c: Cuenta) -> dict[date, Decimal]:
    """What it was worth at each midnight."""
    return {
        date.fromisoformat(x["t"][:10]): Decimal(x["valor"]["centro"])
        for x in c.libro
        if x["que"] == "valora" and x["en_punto"] and x["valor"] and x["t"][11:13] == "00"
    }


def _de_un_dia_a_otro(valen: Mapping[date, Decimal]) -> dict[str, Any] | None:
    """How much it changes in a day, and how little is known of that figure: the error that its
    mean would have if the days had nothing to do with each other."""
    cambian = [v - valen[d - DIA] for d, v in valen.items() if d - DIA in valen]
    dias = len(cambian)
    if dias < 2:
        return None
    media = sum(cambian, CERO) / dias
    varianza = sum(((x - media) ** 2 for x in cambian), CERO) / (dias - 1)
    return {"dias": dias, "media": media, "error": (varianza / dias).sqrt()}


def _cuenta(s: Seguidor, c: Cuenta) -> dict[str, Any]:
    valen = _a_las_cero(c)
    b = s.finales.get(c.nombre) or s.balance(c, c.ultimo)
    # The opening of a day may have come after the account was closed.
    return _balance(replace(b, demora=c.demora(s.aperturas))) | {
        "capital": CARTERA.capital, "partidas": c.partidas, "mercados": _mercados(c),
        "lo_mas_cerca": _lo_mas_cerca(c), "supuesto": c.supuesto, "financiacion": c.financiacion,
        "vueltas": s.juicio.vueltas[c.nombre], "de_un_dia_a_otro": _de_un_dia_a_otro(valen),
        "dudas": [{"t": t, "porque": porque} for t, porque in c.dudas],
        "a_las_cero": {d.isoformat(): x for d, x in valen.items()},
    }  # fmt: skip


def _primas(s: Seguidor) -> dict[str, int]:
    """Of the premium of the portfolio: how many times it was looked at, and what came of it."""
    suyas = [
        x["que"] for x in s.diario if x["cuenta"] == "cartera" and x["que"].startswith("prima")
    ]
    pagan = sum(1 for x in s.diario if x["que"] == "prima" and x["paga"])
    return {
        "miradas": suyas.count("prima"), "pagan": pagan,
        "no_caben": suyas.count("prima que no cabe"), "sin_mirar": suyas.count("prima sin mirar"),
    }  # fmt: skip


def resumen(hecho: Hecho) -> dict[str, Any]:
    s, j = hecho.seguidor, hecho.seguidor.juicio
    with localcontext(CONTEXTO):
        fin = s.concluye()
        salida = {
            "version": hecho.version,
            "arranque": s.arranque,
            "hasta": hecho.hasta,
            "tomas": {
                k: dict(zip(("cuantas", "primera", "ultima"), x, strict=True))
                for k, x in sorted(hecho.tomas.items())
            },
            "acabado": s.acabado,
            "cortado": j.cortado,
            "concluye": None if fin is None else {k: asdict(x) for k, x in fin.items()},
            "cuentas": {c.nombre: _cuenta(s, c) for c in (s.cartera, s.testigo)},
            "visto": {
                cuenta: [
                    {que: asdict(x) | {"parte": x.parte, "llega": juicio.llega(que, x)}
                     for que, x in cosas.items()}
                    for cosas in trimestres
                ]
                for cuenta, trimestres in j.vistos.items()
            },
            "dinero": {
                k: dict(zip(("decidido", "redondeado", "hecho"), x, strict=True))
                for k, x in j.dinero.items()
            },
            "paradas": [asdict(x) for x in j.paradas],
            "dudosas": [asdict(x) for x in j.dudosas.values()],
            "revisiones": [
                {"dia": r.dia, "cartera": _balance(r.cartera), "testigo": _balance(r.testigo),
                 "miradas": [asdict(x) for x in r.miradas]}
                for r in s.revisiones
            ],
            "entregas": [
                {"cuenta": cuenta, "contrato": contrato, "estimada": asdict(a), "usada": asdict(b),
                 "dentro": a.menor <= b.centro <= a.mayor}
                for cuenta, contrato, a, b in s.entregas
            ],
            "aperturas": [
                {"contrato": contrato, "dia": dia, "abre": x}
                for (contrato, dia), x in sorted(s.aperturas.items())
            ],
            "primas": _primas(s),
            "comisiones": [{"desde": t, "huella": x} for t, x in hecho.comisiones],
        }  # fmt: skip
    return en_texto(salida)


# The files.


def _lineas(filas: Iterable[Mapping[str, Any]]) -> bytes:
    texto = "".join(json.dumps(en_texto(x), ensure_ascii=False) + "\n" for x in filas)
    return gzip.compress(texto.encode(), 9, mtime=0)


def archivos(hecho: Hecho) -> dict[str, bytes]:
    """What comes out, by its name. The figures have the fingerprint of the books."""
    s = hecho.seguidor
    libros = {
        "cartera.jsonl.gz": _lineas(s.cartera.libro),
        "testigo.jsonl.gz": _lineas(s.testigo.libro),
        "diario.jsonl.gz": _lineas(s.diario),
    }
    huellas = {k: hashlib.sha256(x).hexdigest() for k, x in libros.items()}
    cifras = resumen(hecho) | {"huellas": huellas}
    return libros | {
        "resumen.json": (json.dumps(cifras, ensure_ascii=False, indent=1) + "\n").encode(),
        "informe.md": informe(cifras).encode(),
    }


def main() -> int:
    opciones = argparse.ArgumentParser(prog="kbot.sombra.rehace")
    for nombre in ("capturas", "decisiones", "salida"):
        opciones.add_argument(f"--{nombre}", type=Path, required=True)
    opciones.add_argument("--hasta", type=datetime.fromisoformat)
    a = opciones.parse_args()
    if a.hasta is not None and a.hasta.tzinfo is None:
        opciones.error("--hasta necesita su zona: 2027-03-29T01:00:00Z")
    try:
        version = congelado.lee()
        congelado.solo_lo_congelado()
    except congelado.SinCongelar as error:
        print(error, file=sys.stderr)
        return 1
    hecho = rehace(
        a.capturas, a.decisiones, declarado(), version.etiqueta, version.arranque, a.hasta
    )
    a.salida.mkdir(parents=True)  # a new one: nothing that was there is written over
    for nombre, cuerpo in archivos(hecho).items():
        (a.salida / nombre).write_bytes(cuerpo)
        print(f"{hashlib.sha256(cuerpo).hexdigest()}  {nombre}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
