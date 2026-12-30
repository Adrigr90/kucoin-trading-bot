"""The report of the evaluation over Kraken's Futures (``02`` §12.7), in Markdown and with its JSON
at the side. Everything it says comes from the JSON."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from kbot.backtest.adverso import BLOCKS, Reading
from kbot.backtest.report import _percent, _r, _regime, _table, _tables

FORMATO: Final = "kbot informe exploratorio de Kraken 1"
LECTURAS: Final[Mapping[str, str]] = {
    Reading.NOT_ENOUGH: "**Sin datos suficientes.** No se dice si gana ni si pierde.",
    Reading.NO: "**Descartada tal como está** en Kraken: su media no es positiva.",
    Reading.FRAGILE: "**Frágil:** lo que gana cabe en un minuto de precio. No sigue.",
    Reading.UNSTABLE: "**Positiva en el modelo, sin estabilidad.** No sigue.",
    Reading.CANDIDATE: "**Candidata en el modelo.** Sigue dependiendo de la ejecución: ni la "
    "horquilla ni la profundidad ni el impacto están medidos. No es rentabilidad acreditada en la "
    "plaza, ni autoriza dinero real.",
}
AVISOS: Final = (
    "**No es una prueba independiente:** es el mismo mercado y son las mismas fechas en que estas "
    "familias ya perdían con los datos de KuCoin.",
    "**Son tres familias a la vez:** que una salga bien por azar es más fácil que con una sola.",
    "**Sesgo de supervivencia:** los contratos son los de más volumen el 30 dic 2026, elegidos con "
    "lo que se sabía ese día.",
    "**Sin la financiación real,** que Kraken cobra cada hora. La supuesta es un esfuerzo, no una "
    "medida ni un tope.",
)


def _numero(value: int) -> str:
    return f"{value:,}".replace(",", ".")


def _lectura(data: Mapping[str, Any]) -> list[str]:
    read = data["lectura"]
    return [
        "## La lectura",
        "",
        LECTURAS[read["lectura"]],
        "",
        "Con los contratos con mercado, y las reglas de `02` §12.7.5, fijadas antes de ejecutar:",
        "",
        _table(
            ["Qué", "Valor", "Se pide"],
            [
                ["Operaciones", _numero(read["operaciones"]), "100 o más"],
                ["R neto medio, base", _r(read["media_base"]), "> 0"],
                ["R neto medio, escenario adverso", _r(read["media_escenario"]), "> 0"],
                ["Tramos positivos", f"{read['tramos_positivos']} de {read['tramos']}", "3 o más"],
                *(
                    [
                        f"Indicador con bloques de {g} semanas",
                        _r(read["indicadores"][str(g)]),
                        "> 0",
                    ]
                    for g in BLOCKS
                ),
            ],
        ),
        "",
        "El indicador es un criterio heurístico de estabilidad, sin ninguna confianza atribuida.",
        "",
    ]


def _universo(title: str, data: Mapping[str, Any]) -> list[str]:
    groups = [("Total", data["total"]), *data["por_tramo"].items()]
    lines = [f"## {title}", "", *_tables(groups)]
    for key, name in (
        ("escenario_adverso", "R neto en el escenario adverso de precios publicados"),
        ("financiacion_supuesta", "R neto con la financiación supuesta"),
    ):
        lines += [
            f"**{name}**",
            "",
            _table(
                ["", "Operaciones", "R medio", "Suma", "Caída máxima"],
                [
                    [
                        group,
                        str(found["resultados"][key]["operaciones"]),
                        *(
                            _r(found["resultados"][key][k])
                            for k in ("media", "suma", "caida_maxima")
                        ),
                    ]
                    for group, found in groups
                ],
            ),
            "",
        ]
    total = data["total"]
    return [
        *lines,
        f"- **Horas medias de una operación:** {_r(total['horas_medias'])}.",
        f"- **Minutos sin vela de la marca,** en que el escenario usa solo la de las operaciones: "
        f"{total['minutos_sin_mark']}.",
        "",
        *_regime(total["regimen"]),
    ]


def texto(data: Mapping[str, Any], record: Path | None = None, captura: Path | None = None) -> str:
    fees = sorted({c["comision_tomador"] for c in data["costes"]["comisiones"]})
    coverage = {c["simbolo"]: c for c in data["cobertura"]}
    lines = [
        data["aviso"],
        "",
        f"# «{data['familia']}» sobre los Futures de Kraken, en el desarrollo",
        "",
        *_lectura(data),
        "## Lo que hay que saber para leerlo",
        "",
        *(f"- {a}" for a in AVISOS),
        "- **El escenario adverso no es una cota de la ejecución** (§12.7.4). Usa el peor precio "
        "publicado de los minutos de entrada y de salida, sobre las operaciones del modelo. Quedan "
        "fuera la horquilla, la profundidad y el impacto, aunque el libro no esté vacío, y lo que "
        "habría cambiado después con otro precio de entrada.",
        "",
        "## Versión, periodo y costes",
        "",
        f"- **Versión:** `{data['version']}`, con la ficha de `02` {data['ficha']}, aprobada.",
        f"- **Particiones consultadas:** {'; '.join(data['particiones_consultadas'])}. La "
        "validación y la prueba no se han leído.",
        f"- **Decisiones tomadas con ellas:** {data['decisiones_tomadas']}",
        f"- **Comisión** por lado, de tomador, en fracción del nocional: {', '.join(fees)}.",
        f"- **Deslizamiento** por ejecución, en fracción del precio: "
        f"{data['costes']['deslizamiento']}. Los costes dobles doblan los dos.",
        "- **Financiación supuesta,** por hora empezada y siempre en contra: "
        f"{data['costes']['financiacion_supuesta_por_hora']} del nocional de entrada.",
        "",
        _table(
            ["Ventana", "Desde", "Hasta", "Calentamiento desde"],
            [
                [s["nombre"], s["desde"], s["hasta"], s["calentamiento_desde"]]
                for s in data["tramos"]
            ],
        ),
        "",
        "## Los contratos",
        "",
        "Con mercado: con alguna operación en al menos el 80 % de sus minutos elegibles. Es un "
        "filtro de actividad, no una garantía de liquidez.",
        "",
        _table(
            ["Contrato", "Minutos elegibles", "Con operaciones", "Con mercado", "Velas presentes",
             "Días no válidos", "Operaciones", "R neto medio", "R neto sumado"],
            [
                [
                    symbol,
                    _numero(a["minutos_elegibles"]),
                    _percent(a["con_operaciones"], a["minutos_elegibles"], "no aplicable"),
                    "sí" if a["con_mercado"] else "no",
                    _percent(coverage[symbol]["numerador"], coverage[symbol]["denominador"], "—"),
                    str(len(coverage[symbol]["dias_no_validos"])),
                    str(net["operaciones"]),
                    _r(net["media"]),
                    _r(net["suma"]),
                ]
                for symbol, a in data["actividad"].items()
                for net in (data["por_contrato"][symbol]["resultados"]["neto"],)
            ],
        ),
        "",
        *_universo("Resultados de los contratos con mercado", data["con_mercado"]),
        *_universo("Resultados de todos los contratos, sin conclusión", data["todos"]),
    ]  # fmt: skip
    if record is not None:
        lines += [f"El registro completo está en `{record.as_posix()}`, fuera del repositorio.", ""]
    if captura is not None:
        lines += [
            f"Las respuestas de Kraken con las comisiones, enteras y con su índice, están en "
            f"`{captura.as_posix()}`, y sus SHA-256, en el JSON.",
            "",
        ]
    return "\n".join(lines)


def escribe(
    name: str,
    data: Mapping[str, Any],
    folder: Path,
    record: Path | None = None,
    captura: Path | None = None,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"kraken_{name}.md"
    path.write_text(texto(data, record, captura), encoding="utf-8", newline="\n")
    figures = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    path.with_suffix(".json").write_text(figures, encoding="utf-8", newline="\n")
    return path
