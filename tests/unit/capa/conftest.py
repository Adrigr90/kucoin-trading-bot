"""Every test of the layer names its rule (``02`` §7.5.16), and its failure says it: a failed
assertion, or an error that had to come and did not, is told as ``R<n> | what``. So the mutants
of ``tools/mutantes_capa.py`` are caught by the rule they break. Any other exception goes as it
is, and measures nothing."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest

HERE = Path(__file__).parent


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if HERE in item.path.parents and item.get_closest_marker("regla") is None:
            raise pytest.UsageError(f"{item.nodeid}: which rule of 02 does it check?")


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> Generator[None, object, object]:
    marker = pyfuncitem.get_closest_marker("regla")
    assert marker is not None
    try:
        return (yield)
    except (AssertionError, pytest.fail.Exception) as error:
        raise AssertionError(f"{marker.args[0]} | {error}") from error
