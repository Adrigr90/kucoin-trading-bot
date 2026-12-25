"""The made-up lives that tools/medir_trabajo.py measures are the ones it says (02 §7.5.19)."""

from __future__ import annotations

import pytest

from kbot.sim import alternativas
from tools import medir_trabajo as tool


def test_each_life_is_dear_for_what_it_says(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(alternativas, "Trabajo", tool._Contado)
    tool._mide("dudas", 3, 1, True, tool.SIN_LIMITE)
    tool._mide("cobros", 3, 3, False, tool.SIN_LIMITE)
    tool._mide("dudas", 3, 1, True, 20)
    dudas, cobros, agotado = (line.split(" | ") for line in capsys.readouterr().out.splitlines())
    assert int(dudas[3].split()[0]) > 3 and cobros[3] == "1 worlds"  # some for each minute
    assert "more than 20 events played" in agotado[3] and agotado[4] == "21 events"
