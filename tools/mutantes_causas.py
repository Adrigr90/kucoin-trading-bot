"""A pytest plugin for ``tools/mutantes_riesgo.py`` (F4E3-22): it writes every cause of each
failing test phase as pytest holds it, the exception objects themselves and not their printed
names, so no kind of exception can pass unnoticed.

A plain exception group (``ExceptionGroup`` or ``BaseExceptionGroup``) is only a container: its
causes are those of its members, nested or not. Any other exception is a cause, a group of
another kind included (Hypothesis' ``FlakyFailure``).

It writes only when ``KBOT_CAUSAS`` names a file: one JSON line per failing phase, with the test,
the phase and its causes (``tipo``, module and qualified name, and ``mensaje``)."""

from __future__ import annotations

import json
import os
from collections.abc import Generator, Iterator

import pytest

CONTAINERS = (ExceptionGroup, BaseExceptionGroup)


def causes(error: BaseException) -> Iterator[BaseException]:
    """The causes of ``error``: itself, or those of each member of a plain group."""
    if type(error) in CONTAINERS:
        for member in error.exceptions:  # type: ignore[attr-defined]
            yield from causes(member)
    else:
        yield error


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    path = os.environ.get("KBOT_CAUSAS")
    if path and report.failed and call.excinfo is not None:
        line = {
            "test": item.nodeid,
            "fase": call.when,
            "causas": [
                {"tipo": f"{type(e).__module__}.{type(e).__qualname__}", "mensaje": str(e)}
                for e in causes(call.excinfo.value)
            ],
        }
        with open(path, "a", encoding="utf-8") as out:
            out.write(json.dumps(line, ensure_ascii=False) + "\n")
    return report
