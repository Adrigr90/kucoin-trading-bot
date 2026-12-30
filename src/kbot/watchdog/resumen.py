"""The daily summary for the owner (``02`` §7.7.9): a text with what the base and the register of
the watchdog say of the UTC day that has ended.

It only reads, and it never says more than what it read. Each thing is asked for apart: one that
cannot be read comes out as «no disponible», never as a zero nor by leaving the line out, and it
does not take the others with it. Without a base there is a summary all the same.

What the account has (its equity, its positions, its halts, what waits for the owner) is of the
moment of the summary; what is counted (evaluations, alerts, starts) is of the day."""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any, Final

import psycopg

from kbot.capa.foto import UNBOUNDED
from kbot.core.instancia import INSTANCE
from kbot.ledger.accounts import MONEDA
from kbot.watchdog.registro import leer

RESUMENES: Final = Path(f"/var/lib/kbot-watchdog{INSTANCE.suffix}/resumen")
DAY: Final = timedelta(days=1)
# Two days and more of what grows most, the marks of the broker. The rows are read from the last
# one back: the tables have no index by their time, and they grow for ever.
FILAS: Final = 400_000
SITIOS: Final = 20  # lines of a list

ULTIMA: Final = """
SELECT e.evaluated_at, e.record, s.state
FROM trading.risk_evaluations e
JOIN trading.risk_states s
  ON s.paper_account_id = e.paper_account_id AND s.seq = e.state_seq
WHERE e.paper_account_id = %(cuenta)s
ORDER BY e.seq DESC LIMIT 1
"""
POSICIONES: Final = """
SELECT p.market, p.symbol, p.direction, p.opened_at
FROM trading.paper_positions p
JOIN LATERAL (
    SELECT s.status FROM trading.position_states s
    WHERE s.paper_account_id = p.paper_account_id AND s.position_id = p.position_id
    ORDER BY s.seq DESC LIMIT 1
) v ON v.status = 'abierta'
WHERE p.paper_account_id = %(cuenta)s
ORDER BY p.opened_at, p.position_id
"""
PARADAS: Final = """
SELECT h.kind, h.recorded_at, h.cause FROM (
    SELECT DISTINCT ON (f.kind) f.kind, f.raised, f.recorded_at, f.cause
    FROM ops.halt_flags f
    WHERE f.paper_account_id = %(cuenta)s
    ORDER BY f.kind, f.seq DESC
) h
WHERE h.raised
ORDER BY h.kind
"""
EVALUACIONES: Final = """
SELECT e.evaluated_at FROM trading.risk_evaluations e
WHERE e.paper_account_id = %(cuenta)s AND e.kind = 'evaluar'
ORDER BY e.seq DESC LIMIT %(filas)s
"""
PUENTE: Final = """
SELECT (
    SELECT min(b.evaluated_at) FROM trading.bridge_evaluations b
    WHERE b.paper_account_id = %(cuenta)s
), (
    SELECT count(*) FROM trading.bridge_evaluations b
    WHERE b.paper_account_id = %(cuenta)s
      AND b.evaluated_at >= %(desde)s AND b.evaluated_at < %(hasta)s
)
"""
ALERTAS: Final = """
SELECT e.recorded_at, e.dedupe_key, e.payload FROM ops.events e
WHERE e.paper_account_id = %(cuenta)s AND e.kind = 'alerta'
ORDER BY e.seq DESC LIMIT %(filas)s
"""
FALLIDOS: Final = """
SELECT e.dedupe_key FROM ops.events e
JOIN ops.event_results r ON r.event_id = e.event_id AND r.terminal AND r.outcome = 'fallido'
WHERE e.paper_account_id = %(cuenta)s
  AND NOT EXISTS (SELECT 1 FROM ops.event_resolutions s WHERE s.event_id = e.event_id)
ORDER BY e.seq
"""
EN_CONFLICTO: Final = """
SELECT a.action_id FROM ops.watchdog_actions a
JOIN LATERAL (
    SELECT s.state FROM ops.watchdog_action_states s
    WHERE s.action_id = a.action_id ORDER BY s.step DESC LIMIT 1
) v ON v.state = 'en_conflicto'
WHERE a.paper_account_id = %(cuenta)s
ORDER BY a.seq
"""
MARCAS: Final = """
SELECT m.recorded_at, m.processed_until FROM trading.stop_watermarks m
WHERE m.paper_account_id = %(cuenta)s
ORDER BY m.seq DESC LIMIT %(filas)s
"""
SESIONES: Final = """
SELECT s.service, count(*) FROM ops.sessions s
WHERE s.paper_account_id = %(cuenta)s
  AND s.started_at >= %(desde)s AND s.started_at < %(hasta)s
GROUP BY s.service
"""
COMISIONES: Final = """
SELECT max(f.received_at) FROM trading.fee_observations f WHERE f.source = 'captura_diaria'
"""
SERVICIOS: Final = ("svc-risk", "svc-broker", "svc-watchdog")
DEL_PROPIETARIO: Final = ("halt_dd", "parada_general", "pausa_propietario")


class NoDisponible(Exception):
    """It cannot be said: what was read does not reach."""


class DiaPorLlegar(ValueError):
    """The summary of a day that has not begun."""


def _hora(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _cifra(value: Any, places: int = 2) -> str:
    """An amount as it is written in Spanish, rounded only to show it."""
    if value is None:
        return "no disponible"
    shown = Decimal(value).quantize(Decimal(1).scaleb(-places), ROUND_HALF_EVEN)
    return f"{shown:,}".translate({ord(","): ".", ord("."): ","})


def _lista(what: Sequence[str]) -> str:
    more = f" y {len(what) - SITIOS} más" if len(what) > SITIOS else ""
    return ", ".join(what[:SITIOS]) + more


@dataclass(frozen=True)
class Resumen:
    """What is asked for a day of an account. ``conn`` is of autocommit: a query that fails does
    not end the others."""

    conn: psycopg.Connection | None
    cuenta: int
    dia: date
    registro: Path
    cadencia: Callable[[], timedelta]  # of the bridge, in the configuration
    at: datetime  # when it is made

    def __post_init__(self) -> None:
        if self.desde > self.at:
            raise DiaPorLlegar(f"el {self.dia} no ha empezado: son las {_hora(self.at)} UTC")

    @property
    def desde(self) -> datetime:
        return datetime(self.dia.year, self.dia.month, self.dia.day, tzinfo=UTC)

    @property
    def hasta(self) -> datetime:
        """The end of the day, or now if it has not ended: what is to come is not a gap."""
        return min(self.desde + DAY, self.at)

    def _filas(self, sql: str) -> list[Any]:
        if self.conn is None:
            raise NoDisponible("sin conexión con la base")
        given = {
            "cuenta": self.cuenta,
            "desde": self.desde,
            "hasta": self.hasta,
            "filas": FILAS,
        }
        return self.conn.execute(sql, given).fetchall()

    def _del_dia(self, sql: str) -> list[Any]:
        """The rows of the day, the oldest first, by the time in their first column, and before
        them the last one of the days before if there is any."""
        rows = self._filas(sql)
        if len(rows) == FILAS and rows[-1][0] >= self.desde:
            raise NoDisponible(f"el día tiene más de {FILAS} filas")
        rows = [row for row in reversed(rows) if row[0] < self.hasta]
        before = sum(row[0] < self.desde for row in rows)
        return rows[max(before - 1, 0) :]

    # -- of the moment ---------------------------------------------------------------------------

    def _ultima(self) -> tuple[datetime, dict[str, Any], dict[str, Any]]:
        rows = self._filas(ULTIMA)
        if not rows:
            raise NoDisponible("nadie ha evaluado la cuenta todavía")
        at, record, state = rows[0]
        return at, json.loads(record)["evaluacion"], json.loads(state)

    def estado(self) -> list[str]:
        at, found, state = self._ultima()
        blocks = _lista(found["account_blocks"]) or "ninguno"
        return [f"modo {state['strategy_mode']}; bloqueos: {blocks} (evaluado {_hora(at)})"]

    def equity(self) -> list[str]:
        at, found, _ = self._ultima()
        value, said = found["valuation"], found["measures"]
        if value is None or value["e_market"] is None:
            raise NoDisponible(f"la evaluación de {_hora(at)} no tiene valoración")
        fall = None if said["drawdown"] is None else Decimal(said["drawdown"]) * 100
        return [
            f"{_cifra(value['e_market'])} {MONEDA}; pérdida del día {_cifra(said['loss'])};"
            f" caída desde el pico {_cifra(fall)} %"
        ]

    def posiciones(self) -> list[str]:
        rows = self._filas(POSICIONES)
        side = {1: "larga", -1: "corta"}
        return [f"{len(rows)} abiertas"] + [
            f"  {market} {symbol} {side[direction]}, desde {_hora(opened)}"
            for market, symbol, direction, opened in rows[:SITIOS]
        ]

    def _paradas(self) -> dict[str, str]:
        halts = {k: f"desde {_hora(at)} ({why})" for k, at, why in self._filas(PARADAS)}
        rows = self._filas(ULTIMA)
        state = json.loads(rows[0][2]) if rows else {}
        for kind, key, how in (
            ("limite_diario", "daily_limit_until", "hasta"),
            ("halt_dd", "halt_dd_since", "desde"),
            ("parada_general", "general_stop_since", "desde"),
        ):
            if rows and state[key] is not None:
                halts[kind] = f"{how} {_hora(datetime.fromisoformat(state[key]))}"
        return halts

    def paradas(self) -> list[str]:
        found = self._paradas()
        if not found:
            return ["ninguna"]
        return [f"{len(found)}", *(f"  {kind} {said}" for kind, said in sorted(found.items()))]

    def propietario(self) -> list[str]:
        failed = [key for (key,) in self._filas(FALLIDOS)]
        unbounded = [name for (name,) in self._filas(UNBOUNDED)]
        conflicts = [name for (name,) in self._filas(EN_CONFLICTO)]
        halts = [kind for kind in self._paradas() if kind in DEL_PROPIETARIO]
        out = [
            f"  {what}: {len(found)} ({_lista(found)})"
            for what, found in (
                ("eventos fallidos", failed),
                ("resultados sin cota", unbounded),
                ("actuaciones del watchdog en conflicto", conflicts),
                ("paradas", halts),
            )
            if found
        ]
        return [f"{len(out)} cosas", *out] if out else ["nada"]

    def comisiones(self) -> list[str]:
        ((last,),) = self._filas(COMISIONES)
        return ["ninguna captura" if last is None else f"última captura, {_hora(last)}"]

    def huella(self) -> list[str]:
        chains, breaks = leer(self.registro)
        if not chains or chains[-1].ultima is None:
            raise NoDisponible("el registro no tiene ninguna línea")
        said = f"{chains[-1].ultima} en {chains[-1].archivo.name}"
        return [said, *(f"  ROTURA en {b.archivo}, línea {b.linea}: {b.motivo}" for b in breaks)]

    # -- of the day ------------------------------------------------------------------------------

    def _cubre(self, first: datetime) -> bool:
        """Whether what begins with that row, the first one there is up to the end of the day,
        says something of all of it. What does not carries from when it speaks (F5E6B-04)."""
        return first <= self.desde

    def evaluaciones(self) -> list[str]:
        times = [at for (at,) in self._del_dia(EVALUACIONES)]
        made = sum(at >= self.desde for at in times)
        if not times:
            return ["0; ninguna antes"]
        edges = [max(times[0], self.desde), *(t for t in times if t >= self.desde), self.hasta]
        gap = _cifra(max(b - a for a, b in pairwise(edges)).total_seconds(), 1)
        if self._cubre(times[0]):
            return [f"{made}; el mayor hueco del día, {gap} s"]
        return [f"{made}; ninguna antes de {_hora(times[0])}; el mayor hueco desde ella, {gap} s"]

    def puente(self) -> list[str]:
        ((first, made),) = self._filas(PUENTE)
        if first is None or first >= self.hasta:
            return ["ninguna todavía"]
        due = -((max(first, self.desde) - self.hasta) // self.cadencia())
        since = "" if self._cubre(first) else f"; ninguna antes de {_hora(first)}"
        return [f"{made} hechas y {due - made} perdidas, de {due}{since}"]

    def alertas(self) -> list[str]:
        kinds = Counter(
            _tipo(key, json.loads(said))
            for at, key, said in self._del_dia(ALERTAS)
            if at >= self.desde
        )
        by_kind = sorted(kinds.items(), key=lambda item: (-item[1], item[0]))
        return [f"{kinds.total()}", *(f"  {kind}: {n}" for kind, n in by_kind)]

    def marca(self) -> list[str]:
        """The mark is as old as the time since it, until the next one is declared."""
        rows = self._del_dia(MARCAS)
        if not rows:
            return ["ninguna marca todavía"]
        ends = [*(at for at, _ in rows[1:]), self.hasta]
        oldest = max(end - until for end, (_, until) in zip(ends, rows, strict=True))
        shown = f"{_cifra(oldest.total_seconds(), 1)} s"
        if self._cubre(rows[0][0]):
            return [shown]
        return [f"sin marca hasta {_hora(rows[0][0])}; la mayor edad desde ella, {shown}"]

    def arranques(self) -> list[str]:
        found = dict(self._filas(SESIONES))
        return [", ".join(f"{name} {found.get(name, 0)}" for name in SERVICIOS)]


def _tipo(key: str, said: dict[str, Any]) -> str:
    """The kind of an alert, without what it is about: by what whoever gives it says in it, and
    that of a liquidation, which carries nothing, by its key."""
    if "actuacion" in said:  # its reason is the detail of a conflict
        return f"actuación del watchdog, {said['estado']}"
    if reason := said.get("motivo"):
        return str(reason)
    if block := said.get("bloqueo"):
        return f"bloqueo {str(block).rpartition(':')[2]}"
    if halt := said.get("parada"):
        return f"parada {halt}"
    if what := said.get("que"):
        return f"avería en {str(what).partition(':')[0]}"
    if "evento" in said:
        return "evento fallido"
    if "motivos" in said:
        return "motivos de la evaluación"
    if ":alerta_liquidacion:" in key:
        return "liquidación que " + ("incumple" if ":incumple:" in key else "vuelve a cumplir")
    return "otra"


DATOS: Final[tuple[tuple[str, Callable[[Resumen], list[str]]], ...]] = (
    ("Estado", Resumen.estado),
    ("Equity", Resumen.equity),
    ("Posiciones", Resumen.posiciones),
    ("Paradas puestas", Resumen.paradas),
    ("Espera al propietario", Resumen.propietario),
    ("Evaluaciones de la cuenta", Resumen.evaluaciones),
    ("Evaluaciones del puente", Resumen.puente),
    ("Alertas del día", Resumen.alertas),
    ("Mayor edad de la marca", Resumen.marca),
    ("Arranques y reconexiones", Resumen.arranques),
    ("Comisiones", Resumen.comisiones),
    ("Última huella del registro", Resumen.huella),
)


def redactar(resumen: Resumen) -> tuple[str, bool]:
    """The text, and whether nothing is missing."""
    ended = resumen.at >= resumen.desde + DAY
    lines = [
        f"kbot, resumen del {resumen.dia.isoformat()} (UTC), cuenta {resumen.cuenta},"
        f" hecho el {_hora(resumen.at)}" + ("" if ended else ", sin acabar el día")
    ]
    whole = True
    for title, read in DATOS:
        try:
            first, *rest = read(resumen)
        except Exception as error:  # whatever it is: the rest of the summary goes on
            whole = False
            why = str(error).partition("\n")[0][:200]
            first, rest = f"no disponible ({type(error).__name__}: {why})", []
        lines += [f"{title}: {first}", *rest]
    return "\n".join(lines) + "\n", whole


def guardar(carpeta: Path, dia: date, texto: str) -> Path:
    """The file of the day, whole or not there. Repeated, the last one stays."""
    path = carpeta / f"{dia.isoformat()}.txt"
    new = path.with_suffix(".nuevo")
    with new.open("w", encoding="utf-8", newline="\n") as file:
        file.write(texto)
        file.flush()
        os.fsync(file.fileno())
    new.replace(path)
    return path


def resumir(
    conectar: Callable[[], psycopg.Connection],
    cuenta: int,
    dia: date,
    registro: Path,
    carpeta: Path,
    cadencia: Callable[[], timedelta],
    at: datetime,
) -> bool:
    """Writes the summary of ``dia`` and prints it, for the journal. Whether nothing is missing. Of
    a day that has not begun, ``DiaPorLlegar``, and nothing is written."""
    asked = Resumen(None, cuenta, dia, registro, cadencia, at)
    conn: psycopg.Connection | None = None
    try:
        conn = conectar()
        conn.read_only, conn.autocommit = True, True
    except psycopg.Error as error:
        print(f"sin la base: {type(error).__name__}: {error}", file=sys.stderr)
    try:
        text, whole = redactar(replace(asked, conn=conn))
    finally:
        if conn is not None:
            conn.close()
    print(text, end="", flush=True)
    guardar(carpeta, dia, text)
    return whole


__all__ = ["RESUMENES", "DiaPorLlegar", "Resumen", "guardar", "redactar", "resumir"]
