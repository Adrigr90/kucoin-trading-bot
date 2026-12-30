"""The eligibility of the archived generations (02 §13.1, point 4, «E4c-4b», points 1 and 4).

A generation G of the day D becomes ``elegible_para_exclusion_backup`` only if, at once:

- (a) its external copy is current (point 2);
- (b) an integral restore ended ``completa`` with ``dias[D]`` ``cargado``, from ``parquet``
  and with the generation G;
- (c) that result is authentic (E4C4-17): a regular file of ``root``, of the group
  ``kbot_archive`` and with mode ``0640``, in ``/srv/kbot/restore/resultados``, opened without
  following links and checked on the open descriptor, not on the path, and decrypted by one
  of the two keys of ``/etc/kbot/age-recipients.txt``.

The base checks (a) and what else it can read; (b) and (c) are checked here, and
``market.make_eligible`` keeps which result credited G and its SHA-256. The retirement checks
(b) and (c) again by itself, as another user (point 6), with :func:`authentic` and
:func:`credited`.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import psycopg

from kbot.core.instancia import INSTANCE

RESULTS = INSTANCE.data / "restore/resultados"
RECIPIENTS = Path("/etc/kbot/age-recipients.txt")
RESULT_FORMAT = "kbot-restauracion-1"  # kbot.restore.steps.RESULT_FORMAT
RESULT_LIMIT = 16 << 20
RESULT_MODE = 0o640


class NotAuthentic(Exception):
    """A result that does not meet (c): it credits nothing."""


@dataclass(frozen=True)
class Result:
    """An authentic result: its identifier (its name without ``.json``), the SHA-256 of its
    bytes and its document."""

    identifier: str
    sha256: str
    document: Mapping[str, Any]


@dataclass
class Report:
    made: list[str] = field(default_factory=list)  # generations that became eligible now
    ignored: list[str] = field(default_factory=list)  # results that are not authentic
    refused: list[str] = field(default_factory=list)  # calls the base refused


def keys(path: Path = RECIPIENTS) -> frozenset[str]:
    """The public keys of the copies, the main one and the recovery one.

    The file is UTF-8, as installed from ``deploy/etc/kbot/age-recipients.txt``: its comments
    are free text (the first one cites 02 §13.1); only the keys must be ASCII (E4C4-38)."""
    found = frozenset(
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    if len(found) != 2:
        raise ValueError(f"{path}: {len(found)} keys, not the main one and the recovery one")
    if not all(key.isascii() for key in found):
        raise ValueError(f"{path}: a key that is not ASCII")
    return found


def authentic(
    directory: Path, name: str, recipients: frozenset[str], *, owner: int, group: int
) -> Result:
    """The result ``name`` of ``directory`` if it meets (c), or :class:`NotAuthentic`.

    The bytes are those of the descriptor whose owner, group and mode were checked: the same
    bytes published by ``kbot_restore``, by any other user, or behind a link credit nothing.
    The document must be an integral restore ``completa``, with its own name as identifier,
    and decrypted by one of the two keys."""
    if not name.endswith(".json") or name != os.path.basename(name) or name.startswith("."):
        raise NotAuthentic(f"{name}: not the name of a result")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(directory / name, flags)
    except OSError as error:
        raise NotAuthentic(f"{name}: cannot be opened without following links") from error
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise NotAuthentic(f"{name}: not a regular file")
        if (info.st_uid, info.st_gid) != (owner, group):
            raise NotAuthentic(f"{name}: not a file of root and kbot_archive")
        if stat.S_IMODE(info.st_mode) != RESULT_MODE:
            raise NotAuthentic(f"{name}: its mode is {stat.S_IMODE(info.st_mode):04o}, not 0640")
        if info.st_size > RESULT_LIMIT:
            raise NotAuthentic(f"{name}: bigger than {RESULT_LIMIT} bytes")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            content = handle.read(RESULT_LIMIT + 1)
    finally:
        os.close(descriptor)
    if len(content) > RESULT_LIMIT:
        raise NotAuthentic(f"{name}: bigger than {RESULT_LIMIT} bytes")
    try:
        document = json.loads(content)
    except ValueError as error:
        raise NotAuthentic(f"{name}: not JSON") from error
    identifier = name[: -len(".json")]
    if not isinstance(document, dict) or document.get("formato") != RESULT_FORMAT:
        raise NotAuthentic(f"{name}: not a restore result")
    if document.get("id") != identifier:
        raise NotAuthentic(f"{name}: it names another request")
    if document.get("tipo") != "integral" or document.get("estado") != "completa":
        raise NotAuthentic(f"{name}: not an integral restore completa")
    if document.get("identidad") not in recipients:
        raise NotAuthentic(f"{name}: not decrypted by a key of the copies")
    if not isinstance(document.get("dias"), dict):
        raise NotAuthentic(f"{name}: no days")
    return Result(identifier, hashlib.sha256(content).hexdigest(), document)


def credited(result: Result) -> dict[date, str]:
    """(b): each day of the result ``cargado`` from ``parquet``, with its generation."""
    found: dict[date, str] = {}
    for day, entry in result.document["dias"].items():
        if (
            isinstance(entry, dict)
            and entry.get("estado") == "cargado"
            and entry.get("fuente") == "parquet"
            and isinstance(entry.get("generacion"), str)
        ):
            found[date.fromisoformat(day)] = entry["generacion"]
    return found


def results(
    directory: Path, recipients: frozenset[str], *, owner: int, group: int, report: Report
) -> Iterator[Result]:
    """Every authentic result of ``directory``, in the order of their names. One that is
    not is ignored and noted, and the step goes on (point 4)."""
    for name in sorted(n for n in os.listdir(directory) if n.endswith(".json")):
        try:
            yield authentic(directory, name, recipients, owner=owner, group=group)
        except NotAuthentic as error:
            report.ignored.append(str(error))


def eligibility(
    connect: Callable[[], psycopg.Connection],
    verify: Callable[[], object],
    *,
    directory: Path = RESULTS,
    recipients: frozenset[str],
    owner: int,
    group: int,
) -> Report:
    """Point 4: the whole verifier first, with its entries, so that (a) is read as it stands;
    then each day of an authentic result whose generation has its external copy current
    goes to ``market.make_eligible``. Idempotent: the same results change nothing."""
    from kbot.archive.externo import external_status, server_generations

    verify()
    report = Report()
    with connect() as conn:
        days = {g: d for g, (d, _) in server_generations(conn).items()}
        current = {g for g, v in external_status(conn).items() if v}
        for result in results(directory, recipients, owner=owner, group=group, report=report):
            for day, generation in sorted(credited(result).items()):
                if generation not in current:
                    continue  # (a) is not met now: a later run, once it is
                if days.get(generation) != day:
                    report.refused.append(f"{result.identifier}: {generation} is not of {day}")
                    continue
                try:
                    with conn.transaction():
                        row = conn.execute(
                            "SELECT market.make_eligible(%s, %s, %s)",
                            (generation, result.identifier, result.sha256),
                        ).fetchone()
                except psycopg.errors.RaiseException as error:  # such as a revocation since
                    report.refused.append(f"{result.identifier}: {generation}: {error}")
                    continue
                if row is not None and row[0] == 1:
                    report.made.append(generation)
    return report
