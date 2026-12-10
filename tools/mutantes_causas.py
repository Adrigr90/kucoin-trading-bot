"""A pytest plugin for ``tools/mutantes_riesgo.py`` (F4E3-22): it writes every cause of each
failing test phase as pytest holds it, the exception objects themselves and not their printed
names, so no kind of exception can pass unnoticed.

A plain exception group (``ExceptionGroup`` or ``BaseExceptionGroup``) is only a container: its
causes are those of its members, nested or not. Any other exception is a cause, a group of
another kind included (Hypothesis' ``FlakyFailure``).

It writes only when ``KBOT_CAUSAS`` names a file, one JSON line each:

* each failing report, of a test phase or of the collection, with the test, the phase and its
  causes (``tipo``, module and qualified name, and ``mensaje``). A failing report without an
  exception, such as an ``XPASS(strict)`` or a failed collection, has no causes;
* at the very end of the session, its close: ``fin``, the exit status, pytest's own count of
  failing reports, the tests it collected, the tests that reached their teardown, and whether
  the session was interrupted (``pytest.exit``, Ctrl+C). A run that ends without it
  (``os._exit``, a crash) did not end, and one whose count differs from the lines written is
  incomplete (F4E3-22, fourth review). One that was interrupted, or that did not take every
  collected test to its teardown, did not run whole, whatever its exit status (fifth review).
  The close also names every omitted report (``omitidas``: a skip in any phase, or an expected
  failure), since an omitted test also reaches its teardown without running (F4E3-28)."""

from __future__ import annotations

import json
import os
from collections.abc import Generator, Iterator
from typing import Any

import pytest

CONTAINERS = (ExceptionGroup, BaseExceptionGroup)


def causes(error: BaseException) -> Iterator[BaseException]:
    """The causes of ``error``: itself, or those of each member of a plain group."""
    if type(error) in CONTAINERS:
        for member in error.exceptions:  # type: ignore[attr-defined]
            yield from causes(member)
    else:
        yield error


# what the close needs to know of the whole session (one pytest process loads the plugin once)
_session: dict[str, Any] = {"interrumpida": False, "terminadas": 0, "omitidas": []}


def _write(line: dict[str, Any]) -> None:
    path = os.environ.get("KBOT_CAUSAS")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(json.dumps(line, ensure_ascii=False) + "\n")


# the outermost wrapper, so it sees the report as the other plugins leave it (an XPASS(strict)
# becomes a failure in the wrapper of pytest's own skipping plugin)
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.failed:
        found = () if call.excinfo is None else causes(call.excinfo.value)
        _write(
            {
                "test": item.nodeid,
                "fase": call.when,
                "causas": [
                    {"tipo": f"{type(e).__module__}.{type(e).__qualname__}", "mensaje": str(e)}
                    for e in found
                ],
            }
        )
    return report


def pytest_collectreport(report: pytest.CollectReport) -> None:
    if report.failed:
        _write({"test": report.nodeid, "fase": "collect", "causas": []})


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    # a skip in setup or from the body, and an xfail, are skipped reports: none of them ran
    # its test, and every test of a measure is required (F4E3-28)
    if report.skipped:
        _session["omitidas"].append(f"{report.nodeid} {report.when}")
    if report.when == "teardown":
        _session["terminadas"] += 1


def pytest_keyboard_interrupt() -> None:
    # pytest calls it for Ctrl+C and for pytest.exit, whatever the return code asked for
    _session["interrumpida"] = True


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    _write(
        {
            "fin": True,
            "estado": int(exitstatus),
            "fallos": session.testsfailed,
            "recogidas": session.testscollected,
            "terminadas": _session["terminadas"],
            "interrumpida": _session["interrumpida"],
            "omitidas": list(_session["omitidas"]),
        }
    )
