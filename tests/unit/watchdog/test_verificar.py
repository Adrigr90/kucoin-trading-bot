"""``python -m kbot.watchdog`` (``02`` §7.7.8; rule PR8): what it says of a register, and the line
of a service that failed."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from kbot.watchdog.__main__ import main, verificar
from kbot.watchdog.registro import Registro, leer

T0 = datetime(2026, 12, 25, 8, 0, tzinfo=UTC)


def check(rule: str, condition: bool, what: str) -> None:
    if not condition:
        raise AssertionError(f"{rule} | {what}")


class Base:
    """The actions that the base has; and what happens while it is asked."""

    def __init__(self, *actions: str, mientras: Any = lambda: None) -> None:
        self.actions, self.mientras = actions, mientras

    def execute(self, *_: Any) -> Any:
        self.mientras()
        return self

    def fetchall(self) -> list[tuple[str]]:
        return [(name,) for name in self.actions]


@pytest.fixture
def reg(tmp_path: Path) -> Registro:
    found = Registro(tmp_path, lambda: T0)
    found.abrir_ronda()
    photo = found.guardar_foto(b"{}")
    line = found.anotar("infraccion", {"cuenta": 1, "foto_sha256": photo})
    found.anotar("actuacion", {"actuacion": "a", "infraccion": line.huella})
    found.anotar("resultado", {"actuacion": "a", "estado": "aplicada"})
    found.cerrar_ronda()
    return found


def la_unica(found: list[str]) -> str:
    check("PR8", len(found) == 1, f"{found}")
    return found[0]


def test_a_register_that_holds(reg: Registro) -> None:
    check("PR8", verificar(reg.carpeta) == [], f"{verificar(reg.carpeta)}")
    found = verificar(reg.carpeta, (Base("a"), 1))  # type: ignore[arg-type]
    check("PR8", found == [], f"{found}")


def test_what_only_one_of_the_two_has(reg: Registro) -> None:
    reg.anotar("actuacion", {"actuacion": "b", "origen": "x"})  # it may not have got there yet
    only = la_unica(verificar(reg.carpeta, (Base(), 1)))  # type: ignore[arg-type]
    check("PR8", only == "actuación a: con resultado y sin estar en la base", only)
    only = la_unica(verificar(reg.carpeta, (Base("a", "c"), 1)))  # type: ignore[arg-type]
    check("PR8", only == "actuación c: en la base y no en el registro", only)


def test_the_watchdog_may_go_on_meanwhile(reg: Registro) -> None:
    def another() -> None:
        reg.anotar("actuacion", {"actuacion": "b", "origen": "x"})
        reg.anotar("resultado", {"actuacion": "b", "estado": "en_conflicto"})

    found = verificar(reg.carpeta, (Base("a", "b", mientras=another), 1))  # type: ignore[arg-type]
    check("PR8", found == [], f"one that came meanwhile: {found}")


def test_what_is_missing_or_changed(reg: Registro) -> None:
    chain = reg.carpeta / "registro-1.jsonl"
    whole = chain.read_bytes()
    chain.write_bytes(b"".join(whole.splitlines(keepends=True)[:2]))
    one = la_unica(verificar(reg.carpeta))
    check("PR8", "falta la línea que nombra la última ronda" in one, one)
    chain.write_bytes(whole.replace(b"aplicada", b"superada"))
    check("PR8", any("su huella no es la suya" in x for x in verificar(reg.carpeta)), "changed")
    chain.write_bytes(whole)
    next((reg.carpeta / "fotos").iterdir()).write_bytes(b"x")
    one = la_unica(verificar(reg.carpeta))
    check("PR8", "su foto no está" in one, one)
    (reg.carpeta / "ronda").unlink()
    check("PR8", "ronda: falta el archivo" in verificar(reg.carpeta), "without its round")


def test_the_order(reg: Registro, capsys: pytest.CaptureFixture[str]) -> None:
    where = ["--registro", str(reg.carpeta)]
    check("PR8", main([*where, "verificar"]) == 0, capsys.readouterr().out)
    check("PR8", main([*where, "alerta", "svc-risk.service"]) == 0, capsys.readouterr().err)
    last = leer(reg.carpeta)[0][-1].lineas[-1]
    check("PR8", (last.clase, last.datos) == ("fallo", {"unidad": "svc-risk.service"}), f"{last}")
    reg.anotar("vuelta", {})  # and the watchdog goes on after it
    check("PR8", main([*where, "verificar"]) == 0, capsys.readouterr().out)
    next((reg.carpeta / "fotos").iterdir()).unlink()
    check("PR8", main([*where, "verificar"]) == 1, "a register that does not hold")
    check("PR8", main(["--registro", str(reg.carpeta / "no"), "verificar"]) == 2, "without it")


def test_a_failure_while_the_watchdog_looks_is_no_loss(reg: Registro) -> None:
    """The alert of systemd opens the register with the round of the watchdog open."""
    reg.abrir_ronda()
    check("PR8", main(["--registro", str(reg.carpeta), "alerta", "x"]) == 0, "it does not write")
    reg.cerrar_ronda()
    check("PR11", Registro(reg.carpeta, lambda: T0).sin_evidencia() == (), "something was lost")
