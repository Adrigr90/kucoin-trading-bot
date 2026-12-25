"""The configuration of the processes (02 §7.7.4): whole, or no process starts."""

from __future__ import annotations

import json
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from kbot.procesos.__main__ import CONFIGURACION, main
from kbot.procesos.configuracion import ConfiguracionInvalida, leer, versiones
from kbot.puente.calendario import Calendario
from kbot.risk.params import RiskParameters
from kbot.sim.trabajo import B_TRABAJO
from tests.unit.capa.test_parametros import Carpeta
from tests.unit.risk.support import LIMITS

REPO = Path(__file__).resolve().parents[3]
SEC = timedelta(seconds=1)


@pytest.fixture
def dicho() -> dict[str, Any]:
    return dict(json.loads((REPO / CONFIGURACION).read_text(encoding="utf-8")))


def escrita(root: Path, said: Any) -> Path:
    path = root / "procesos.json"
    path.write_text(json.dumps(said), encoding="utf-8")
    return path


def test_the_installed_one_is_whole_and_agrees_with_the_approved_set(dicho: dict[str, Any]) -> None:
    found = leer(REPO / CONFIGURACION, REPO)
    assert found.limites == LIMITS, "PR2 | the limits are not the ones of the DM"
    assert found.calendario == Calendario(), "PR10 | the calendar is not the one of §7.4.2"
    assert found.modelo.L == 2 * SEC and found.latencia > timedelta(0)
    assert found.modelo.b_trabajo == B_TRABAJO
    given = (REPO / dicho["riesgo"]["conjunto"]).read_bytes()
    params = RiskParameters.model_validate_json(given)
    limit = found.modelo.ejecucion + found.modelo.L
    assert limit == timedelta(seconds=params.tau_exec_seconds), "PR12 | two tau_exec"
    # its capture is not in the repository: the set in force goes on without it
    assert found.propuesta is None and found.propuesta_invalida is not None
    assert {family for family, _ in found.fichas} == {"tendencia", "breakout", "reversion_media"}
    bridge = found.puente(7, "r")
    assert (bridge.cuenta, bridge.run_id, bridge.L, bridge.V) == (7, "r", 2 * SEC, 20 * SEC)


@pytest.mark.parametrize(
    ("block", "name"),
    [("puente", n) for n in ("cadencia_ms", "margen_ms", "tolerancia_ms", "admision_ms")]
    + [
        ("simulador", n)
        for n in ("L_ms", "V_ms", "lambda_ms", "c_ms", "delta_ms", "ejecucion_ms", "b_ramas",
                  "b_trabajo")
    ]
    + [("riesgo", n) for n in ("conjunto", "aprobados", "registro", "captura")],
)  # fmt: skip
def test_nothing_has_a_default_value(
    dicho: dict[str, Any], tmp_path: Path, block: str, name: str
) -> None:
    del dicho[block][name]
    with pytest.raises(ConfiguracionInvalida, match=name):
        leer(escrita(tmp_path, dicho), REPO)


@pytest.mark.parametrize(
    ("block", "changes"),
    [
        ("puente", {"cadencia_ms": 7_000}),  # it does not divide a minute
        ("puente", {"margen_ms": -1}),
        ("simulador", {"lambda_ms": 0.2}),
        ("simulador", {"delta_ms": 30_000}),  # half a minute
        ("simulador", {"V_ms": 0}),
        ("simulador", {"b_ramas": 0}),
        ("simulador", {"q_ms": 5}),
    ],
)
def test_what_nobody_can_use_starts_nothing(
    dicho: dict[str, Any], tmp_path: Path, block: str, changes: dict[str, Any]
) -> None:
    dicho[block] |= changes
    with pytest.raises(ConfiguracionInvalida):
        leer(escrita(tmp_path, dicho), REPO)


def test_its_set_is_proposed_only_with_its_same_tau_exec(
    dicho: dict[str, Any], tmp_path: Path
) -> None:
    files = Carpeta(tmp_path)
    seconds = files.params.tau_exec_seconds
    dicho["riesgo"] = {
        "conjunto": str(files.set),
        "aprobados": str(files.approved),
        "registro": str(files.record),
        "captura": str(files.capture),
    }
    dicho["simulador"]["ejecucion_ms"] = seconds * 1000 - 2000
    found = leer(escrita(tmp_path, dicho), REPO)
    assert found.propuesta is not None and found.propuesta.parametros == files.params
    assert found.aprobados == files.approved, "PR2 | other approvals"
    dicho["simulador"]["ejecucion_ms"] += 1
    with pytest.raises(ConfiguracionInvalida, match="tau_exec"):
        leer(escrita(tmp_path, dicho), REPO)


def test_a_version_that_is_not_known_yet_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    head = subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True).strip()
    version, digest = versiones(REPO), "a" * 64
    found = version(head, digest)
    assert found is not None and found.endswith("+" + digest) and not found.startswith(head)
    assert version("0" * 40, digest) is None and version(head, "?") is None
    asked: list[str] = []

    def once_there(_: Path, name: str) -> str:
        asked.append(name)
        return "v"

    monkeypatch.setattr("kbot.procesos.configuracion.risk_version_of", once_there)
    assert [version("0" * 40, digest) for _ in range(2)] == ["v", "v"]
    assert version(head, digest) == found and len(asked) == 1, "a known one is asked again"


def test_the_process_ends_with_2_without_its_configuration(tmp_path: Path) -> None:
    given = ["broker", "--cuenta", "1", "--repositorio", str(REPO)]
    assert main([*given, "--configuracion", str(tmp_path / "nada.json")]) == 2
