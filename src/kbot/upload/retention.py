"""The retention of the bucket (D25; 02 §13.1, point 4, E4c-2, points 3.5 and 3.6).

Only verified copies count. Of the hot copies stay the newest hourly ones, the first of
each of the last UTC days and the first of each of the last ISO weeks (from Monday, UTC);
a copy in several classes stays once. Of the copies taken before an update and of the
global objects, the last two.

A sealed-day copy *S* leaves the bucket only under the residual of R-E4-01, with the
authorization of the base («E4c-4b», point 7): what a manifest says is of its snapshot and
never suffices. The service gives the base the **backups** of *S*: the generations of its
day *D* on which some examined copy relies to restore *D* without *S*,

* those that the copies leaving *D* out by class 2 fix;
* and, of each copy that fixes *S* by class 1, the generation of *D* with which its own
  manifest has it restorable without *S*.

If a copy that fixes *S* has none, *S* stays until that copy leaves the retention. The base
checks that *D* is eligible and that every backup is of *D* with its external copy current.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

# The fields of the identity of a copy in the bucket (kbot.upload.state.IDENTITY, without
# the moment of its verification).
IDENTITY = ("objeto", "sha256", "objeto_manifiesto", "sha256_manifiesto")
HOURLY = 3
DAILY = 7
WEEKLY = 2
PREVIA = 2
GLOBALS = 2


@dataclass(frozen=True)
class Dependency:
    """A retained copy left out a day relying on the copy of that day in the bucket."""

    copy: str  # the copy that depends
    day_copy: str  # the sealed-day copy it relies on
    generation: str | None  # the generation its manifest fixes for the day
    # The exact identity of that sealed-day copy in the bucket, as the manifest fixes it
    # (E4C2-09): only these objects with these SHA-256 restore the copy that depends.
    objeto: str | None = None
    sha256: str | None = None
    objeto_manifiesto: str | None = None
    sha256_manifiesto: str | None = None

    def identity(self) -> tuple[str | None, ...]:
        return (self.objeto, self.sha256, self.objeto_manifiesto, self.sha256_manifiesto)


def copy_time(name: str, prefix: str) -> datetime:
    """The moment in the name of a copy: ``<prefix>YYYYMMDDTHHMMSSZ``."""
    return datetime.strptime(name[len(prefix) :], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def keep_hot(
    copies: Sequence[tuple[str, datetime]],
    hourly: int = HOURLY,
    daily: int = DAILY,
    weekly: int = WEEKLY,
) -> set[str]:
    """The hot copies that stay, of the verified ones given with their moments."""
    ordered = sorted(copies, key=lambda item: (item[1], item[0]))
    keep = {name for name, _ in ordered[-hourly:]} if hourly else set()
    first_of_day: dict[date, str] = {}
    first_of_week: dict[tuple[int, int], str] = {}
    for name, made in ordered:
        first_of_day.setdefault(made.astimezone(UTC).date(), name)
        iso = made.astimezone(UTC).isocalendar()
        first_of_week.setdefault((iso.year, iso.week), name)
    if daily:
        keep.update(first_of_day[day] for day in sorted(first_of_day)[-daily:])
    if weekly:
        keep.update(first_of_week[week] for week in sorted(first_of_week)[-weekly:])
    return keep


def keep_last(names: Iterable[str], count: int) -> set[str]:
    """The last ``count`` copies of a class whose names sort by time."""
    ordered = sorted(names)
    return set(ordered[-count:]) if count else set()


@dataclass(frozen=True)
class Summary:
    """What the deletion of a sealed-day copy needs of the manifest of a hot copy or of a
    copy taken before an update («E4c-4b», point 7): its number, the sealed-day copies it
    fixes by class 1, and the days it leaves out by class 2 with their generations."""

    copy: str
    number: int | None
    dependencies: tuple[Dependency, ...]
    by_generation: tuple[tuple[str, str], ...]  # (the day in ISO, its generation)

    def entry(self) -> dict[str, object]:
        """The entry of the index of the dependencies (``dependencias.json``)."""
        return {
            "numero_copia": self.number,
            "dependencias": [d.__dict__ for d in self.dependencies],
            "clase2": [{"dia": day, "generacion": g} for day, g in self.by_generation],
        }

    @classmethod
    def of_entry(cls, copy: str, entry: object) -> Summary:
        """An entry of the index; one of before «E4c-4b», or not whole, raises ValueError
        and is read again from the manifest in the bucket."""
        if not isinstance(entry, dict) or set(entry) != {"numero_copia", "dependencias", "clase2"}:
            raise ValueError(f"{copy}: an entry of the index of before E4c-4b")
        items = entry["dependencias"]
        if not isinstance(items, list) or any(
            not isinstance(i, dict) or "sha256" not in i for i in items
        ):
            raise ValueError(f"{copy}: dependencies of before E4C2-09")
        number = entry["numero_copia"]
        return cls(
            copy=copy,
            number=None if number is None else int(number),
            dependencies=tuple(Dependency(**item) for item in items),
            by_generation=tuple(
                (str(item["dia"]), str(item["generacion"])) for item in entry["clase2"]
            ),
        )


def summary_of(manifest: Mapping[str, object]) -> Summary:
    """The summary of a manifest; a malformed one raises ValueError, KeyError or TypeError."""
    by_generation = []
    for item in manifest.get("dias_excluidos", []) or []:  # type: ignore[union-attr]
        if not isinstance(item, dict):
            raise ValueError("an omitted day that is not an object")
        if item.get("copia_de_dia") is None and item.get("generacion") is not None:
            by_generation.append(
                (date.fromisoformat(str(item["dia"])).isoformat(), str(item["generacion"]))
            )
    number = manifest.get("numero_copia")
    return Summary(
        copy=str(manifest["nombre"]),
        number=None if number is None else int(number),  # type: ignore[call-overload]
        dependencies=tuple(dependencies_of(manifest)),
        by_generation=tuple(by_generation),
    )


def backups(day_copy: str, day: date, summaries: Iterable[Summary]) -> set[str] | None:
    """The backups of the sealed-day copy of ``day`` among the examined copies, or None
    when one of them fixes it by class 1 without a generation: then it stays."""
    found: set[str] = set()
    for summary in summaries:
        for dependency in summary.dependencies:
            if dependency.day_copy != day_copy:
                continue
            if dependency.generation is None:
                return None
            found.add(dependency.generation)
        found.update(g for d, g in summary.by_generation if d == day.isoformat())
    return found


def last_run(summaries: Iterable[Summary]) -> int:
    """The greatest number of the copies examined (E4C4-29): a copy published after it,
    which the service did not see, makes the base refuse the authorization."""
    return max((s.number for s in summaries if s.number is not None), default=0)


def dependencies_of(manifest: Mapping[str, object]) -> list[Dependency]:
    """The sealed-day copies a hot copy relies on, from its manifest."""
    found = []
    for item in manifest.get("dias_excluidos", []) or []:  # type: ignore[union-attr]
        if not isinstance(item, dict):
            raise ValueError("an omitted day that is not an object")
        if item.get("copia_de_dia") is None:
            continue  # left out by its generation: no sealed-day copy is needed
        generation = item.get("generacion")
        found.append(
            Dependency(
                copy=str(manifest["nombre"]),
                day_copy=str(item["copia_de_dia"]["copia"]),
                generation=None if generation is None else str(generation),
                **{
                    key: None
                    if item["copia_de_dia"].get(key) is None
                    else str(item["copia_de_dia"][key])
                    for key in IDENTITY
                },
            )
        )
    return found
