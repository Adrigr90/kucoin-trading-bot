"""The consumption of the server, every 5 minutes (02 §13.1, point 5, E4d; point 83, F2-A12).

    python -m kbot.ops.consumo muestra                 one sample, appended to the CSV of the day
    python -m kbot.ops.consumo resumen --desde --hasta  what the CSV files say about a period
    python -m kbot.ops.consumo comprobar               the check of 04_verificar.sh

It reads only files any user can read: the cgroups of a fixed list of units, and /proc. It
needs no network and no privileges: ``kbot-consumo.service`` runs it with a dynamic user.

The CSV is long: one row per measure, ``instante,ambito,medida,valor``, the value an integer,
the counters as they are (the summary takes the differences). One file per UTC day,
``consumo-AAAA-MM-DD.csv``; each sample is appended in one write and synced, and a reader
skips a last line a crash left incomplete.
"""

from __future__ import annotations

import argparse
import itertools
import os
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

DIRECTORY = Path("/var/log/kbot")
HEADER = "instante,ambito,medida,valor\n"
KEEP_DAYS = 35  # files older than this go at every sample
FRESH = timedelta(minutes=15)  # the check: the newest sample is younger than this
MACHINE = "maquina"

# The units whose cgroups are read, by the name used in the CSV. A template's instances are
# read through its slice: they come and go.
UNITS: tuple[tuple[str, str], ...] = (
    ("svc-ingest", "system.slice/svc-ingest.service"),
    ("postgresql", "system.slice/system-postgresql.slice"),
    ("kbot-backup", "system.slice/kbot-backup.service"),
    ("kbot-backup-previa", "system.slice/kbot-backup-previa.service"),
    ("kbot-backup-globals", "system.slice/kbot-backup-globals.service"),
    ("kbot-upload", "system.slice/kbot-upload.service"),
    ("kbot-archive-daily", "system.slice/kbot-archive-daily.service"),
    ("kbot-archive-externo", "system.slice/kbot-archive-externo.service"),
    ("kbot-restaurar", "system.slice/kbot-restaurar.service"),
    ("kbot-restaurar-ejecutar", "system.slice/system-kbot\\x2drestaurar\\x2dejecutar.slice"),
    ("kbot-ensayo", "system.slice/kbot-ensayo.service"),
    ("kbot-ensayo-copia", "system.slice/kbot-ensayo-copia.service"),
    ("kbot-metricas", "system.slice/kbot-metricas.service"),
    ("oracle-cloud-agent", "system.slice/snap.oracle-cloud-agent.oracle-cloud-agent.service"),
)


def _free(path: str) -> tuple[int, int]:
    """Free bytes for an unprivileged user, and the size, of the file system of ``path``."""
    stats = os.statvfs(path)  # type: ignore[attr-defined,unused-ignore]
    return stats.f_bavail * stats.f_frsize, stats.f_blocks * stats.f_frsize


def _device(path: str) -> tuple[int, int]:
    """The major and minor numbers of the device that holds ``path``."""
    dev = os.stat(path).st_dev
    return os.major(dev), os.minor(dev)  # type: ignore[attr-defined,unused-ignore]


@dataclass(frozen=True)
class Sources:
    """Where a sample reads from; the tests give fake trees and functions."""

    proc: Path = Path("/proc")
    cgroup: Path = Path("/sys/fs/cgroup")
    data: str = "/srv/kbot"
    free: Callable[[str], tuple[int, int]] = _free
    device: Callable[[str], tuple[int, int]] = _device


@dataclass(frozen=True)
class Row:
    instante: datetime
    ambito: str
    medida: str
    valor: int


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="ascii").split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _keyed(path: Path) -> dict[str, int]:
    """A file of ``key value`` lines, such as cpu.stat."""
    values: dict[str, int] = {}
    for line in path.read_text(encoding="ascii").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            values[parts[0]] = int(parts[1])
    return values


def units(cgroup: Path) -> Iterator[tuple[str, str, int]]:
    """``(ambito, medida, valor)`` of each unit of the list: ``activo`` 1 with its CPU and
    memory if its cgroup exists now, else ``activo`` 0 alone."""
    for name, relative in UNITS:
        folder = cgroup / relative
        try:
            usage = _keyed(folder / "cpu.stat")["usage_usec"]
        except (OSError, KeyError):
            yield name, "activo", 0
            continue
        yield name, "activo", 1
        yield name, "cpu_usec", usage
        for measure, filename in (("memoria", "memory.current"), ("memoria_pico", "memory.peak")):
            value = _read_int(folder / filename)
            if value is not None:
                yield name, measure, value


def machine(sources: Sources) -> Iterator[tuple[str, str, int]]:
    """``(ambito, medida, valor)`` of the whole machine."""
    proc = sources.proc
    # /proc/stat: user nice system idle iowait irq softirq steal (guest is inside user).
    ticks = [
        int(x) for x in (proc / "stat").read_text(encoding="ascii").splitlines()[0].split()[1:9]
    ]
    yield MACHINE, "cpu_ticks", sum(ticks)
    yield MACHINE, "cpu_ticks_inactiva", ticks[3] + ticks[4]
    yield MACHINE, "cpu_ticks_robada", ticks[7]
    memory = {}
    for line in (proc / "meminfo").read_text(encoding="ascii").splitlines():
        key, _, rest = line.partition(":")
        memory[key] = int(rest.split()[0]) * 1024
    for measure, key in (
        ("memoria_total", "MemTotal"),
        ("memoria_disponible", "MemAvailable"),
        ("memoria_cache", "Cached"),
        ("memoria_compartida", "Shmem"),
    ):
        yield MACHINE, measure, memory[key]
    load = (proc / "loadavg").read_text(encoding="ascii").split()
    yield MACHINE, "carga_1m_centesimas", round(float(load[0]) * 100)
    for resource in ("cpu", "memory", "io"):
        try:
            some = (proc / "pressure" / resource).read_text(encoding="ascii").splitlines()[0]
        except OSError:
            continue
        avg60 = dict(part.split("=") for part in some.split()[1:])["avg60"]
        yield MACHINE, f"presion_{resource}_centesimas", round(float(avg60) * 100)
    major, minor = sources.device(sources.data)
    for line in (proc / "diskstats").read_text(encoding="ascii").splitlines():
        fields = line.split()
        if int(fields[0]) == major and int(fields[1]) == minor:
            # Sectors of 512 bytes, whatever the disk's own sector (Documentation/iostats).
            yield MACHINE, "disco_leidos_bytes", int(fields[5]) * 512
            yield MACHINE, "disco_escritos_bytes", int(fields[9]) * 512
            break
    received = sent = 0
    for line in (proc / "net" / "dev").read_text(encoding="ascii").splitlines()[2:]:
        name, _, counters = line.partition(":")
        if name.strip() == "lo":
            continue
        numbers = counters.split()
        received += int(numbers[0])
        sent += int(numbers[8])
    yield MACHINE, "red_recibidos_bytes", received
    yield MACHINE, "red_enviados_bytes", sent
    for label, path in (("raiz", "/"), ("datos", sources.data)):
        free, size = sources.free(path)
        yield MACHINE, f"libre_{label}_bytes", free
        yield MACHINE, f"total_{label}_bytes", size


def sample(sources: Sources, now: datetime) -> list[Row]:
    instant = now.astimezone(UTC).replace(microsecond=0)
    measures = list(units(sources.cgroup)) + list(machine(sources))
    return [Row(instant, ambito, medida, valor) for ambito, medida, valor in measures]


def _filename(day: date) -> str:
    return f"consumo-{day.isoformat()}.csv"


def _line(row: Row) -> str:
    return f"{row.instante.isoformat()},{row.ambito},{row.medida},{row.valor}\n"


def append(directory: Path, rows: list[Row]) -> Path:
    """Add one sample to the file of its UTC day in one write, and sync it."""
    path = directory / _filename(rows[0].instante.date())
    text = "".join(_line(row) for row in rows)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags, 0o640)
    try:
        if os.fstat(descriptor).st_size == 0:
            text = HEADER + text
        os.write(descriptor, text.encode("ascii"))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return path


def _day(path: Path) -> date | None:
    name = path.name
    if not (name.startswith("consumo-") and name.endswith(".csv")):
        return None
    try:
        return date.fromisoformat(name[len("consumo-") : -len(".csv")])
    except ValueError:
        return None


def files(directory: Path) -> list[tuple[date, Path]]:
    found = [(_day(path), path) for path in directory.iterdir()]
    return sorted((day, path) for day, path in found if day is not None)


def prune(directory: Path, today: date, keep: int = KEEP_DAYS) -> list[Path]:
    """Remove the files of days more than ``keep`` days before ``today``."""
    removed = []
    for day, path in files(directory):
        if day < today - timedelta(days=keep):
            path.unlink()
            removed.append(path)
    return removed


def read(paths: Iterable[Path]) -> Iterator[Row]:
    """The rows of the files, skipping the header and any line that does not parse. A line
    counts only with its newline: a crash can cut the last one anywhere, even in the middle of
    a number, where what is left still parses (``1000`` cut to ``1``)."""
    for path in paths:
        for whole in path.read_text(encoding="ascii", errors="replace").splitlines(keepends=True):
            if not whole.endswith("\n"):
                continue
            line = whole.rstrip("\r\n")
            parts = line.split(",")
            if len(parts) != 4 or line == HEADER.strip():
                continue
            try:
                instant = datetime.fromisoformat(parts[0])
                value = int(parts[3])
            except ValueError:
                continue
            if instant.tzinfo is None:
                continue
            yield Row(instant, parts[1], parts[2], value)


@dataclass
class Scope:
    """What a period says about one unit or the machine."""

    cpu: list[float] = field(default_factory=list)  # % of one core, or of the machine
    cpu_segundos: list[float] = field(default_factory=list)  # each interval's length
    memoria: list[int] = field(default_factory=list)
    memoria_pico: int | None = None
    presion: dict[str, int] = field(default_factory=dict)
    muestras: int = 0
    # The free space of each file system at the first and the last sample of the period.
    libre_inicio: dict[str, int] = field(default_factory=dict)
    libre_fin: dict[str, int] = field(default_factory=dict)


def summarize(rows: Iterable[Row]) -> dict[str, Scope]:
    """Per scope: the CPU between consecutive samples (an interval whose counter went down,
    after a restart, does not count), the memory and its peak; for the machine also the
    used memory and the highest pressure."""
    by_instant: dict[datetime, dict[tuple[str, str], int]] = defaultdict(dict)
    for row in rows:
        by_instant[row.instante][(row.ambito, row.medida)] = row.valor
    instants = sorted(by_instant)
    scopes: dict[str, Scope] = defaultdict(Scope)
    for instant in instants:
        values = by_instant[instant]
        for (ambito, medida), value in values.items():
            scope = scopes[ambito]
            if medida == "activo" and value == 1:
                scope.muestras += 1
            elif medida == "memoria":
                scope.memoria.append(value)
            elif medida == "memoria_pico":
                scope.memoria_pico = max(value, scope.memoria_pico or 0)
            elif medida.startswith("presion_"):
                scope.presion[medida] = max(value, scope.presion.get(medida, 0))
            elif medida.startswith("libre_"):
                scope.libre_inicio.setdefault(medida, value)
                scope.libre_fin[medida] = value
        if (MACHINE, "memoria_total") in values:
            used = values[(MACHINE, "memoria_total")] - values[(MACHINE, "memoria_disponible")]
            scopes[MACHINE].memoria.append(used)
            scopes[MACHINE].muestras += 1
    for before, after in itertools.pairwise(instants):
        old, new = by_instant[before], by_instant[after]
        wall = (after - before).total_seconds() * 1_000_000
        for ambito in {a for a, m in new if m == "cpu_usec"}:
            key = (ambito, "cpu_usec")
            if key in old and new[key] >= old[key] and wall > 0:
                scopes[ambito].cpu.append(100 * (new[key] - old[key]) / wall)
                scopes[ambito].cpu_segundos.append(wall / 1_000_000)
        total, idle = (MACHINE, "cpu_ticks"), (MACHINE, "cpu_ticks_inactiva")
        if total in old and total in new and new[total] > old[total] and new[idle] >= old[idle]:
            busy = 1 - (new[idle] - old[idle]) / (new[total] - old[total])
            scopes[MACHINE].cpu.append(100 * busy)
            scopes[MACHINE].cpu_segundos.append(wall / 1_000_000)
    return dict(scopes)


def weighted_mean(scope: Scope) -> float:
    """The CPU of the period: each interval weighs its length (E4D-04), so 5 minutes at
    0 % and 15 at 100 % give 75 %, not 50 %."""
    seconds = sum(scope.cpu_segundos)
    return sum(r * s for r, s in zip(scope.cpu, scope.cpu_segundos, strict=True)) / seconds


def _mib(value: float) -> str:
    return f"{value / 2**20:.0f} MiB"


def report(scopes: dict[str, Scope], start: datetime, end: datetime) -> str:
    lines = [f"Consumo de {start.isoformat()} a {end.isoformat()}", ""]
    lines.append(
        "ambito; muestras; CPU media y máxima (% de un núcleo; la máquina, % del total); "
        "memoria máxima; pico"
    )
    for name in [MACHINE] + [n for n, _ in UNITS]:
        scope = scopes.get(name)
        if scope is None or scope.muestras == 0:
            continue
        cpu = f"{weighted_mean(scope):.1f} y {max(scope.cpu):.1f}" if scope.cpu else "—"
        memory = _mib(max(scope.memoria)) if scope.memoria else "—"
        peak = _mib(scope.memoria_pico) if scope.memoria_pico is not None else "—"
        lines.append(f"{name}; {scope.muestras}; {cpu}; {memory}; {peak}")
    pressure = scopes.get(MACHINE, Scope()).presion
    if pressure:
        lines.append("")
        lines.append(
            "presión máxima (avg60): "
            + ", ".join(
                f"{k[len('presion_') : -len('_centesimas')]} {v / 100:.2f} %"
                for k, v in sorted(pressure.items())
            )
        )
    machine = scopes.get(MACHINE, Scope())
    grown = []
    for key, end_free in sorted(machine.libre_fin.items()):
        growth = (machine.libre_inicio[key] - end_free) / 2**20
        grown.append(f"{key[len('libre_') : -len('_bytes')]} {growth:+.0f} MiB")
    if grown:
        lines.append("lo ocupado creció: " + ", ".join(grown))
    return "\n".join(lines) + "\n"


def check(directory: Path, now: datetime) -> list[str]:
    """The problems the check of 04_verificar.sh reports: an old newest sample, or a file
    older than the retention."""
    problems = []
    found = files(directory) if directory.is_dir() else []
    newest = None
    for _, path in found[-2:]:
        for row in read([path]):
            newest = row.instante if newest is None else max(newest, row.instante)
    if newest is None:
        problems.append(f"no sample in {directory}")
    elif now - newest > FRESH:
        problems.append(f"the newest sample is from {newest.isoformat()}, {now - newest} ago")
    today = now.astimezone(UTC).date()
    for day, path in found:
        if day < today - timedelta(days=KEEP_DAYS):
            problems.append(f"{path.name} is older than {KEEP_DAYS} days")
    return problems


def _parse_instant(text: str) -> datetime:
    instant = datetime.fromisoformat(text)
    return instant if instant.tzinfo is not None else instant.replace(tzinfo=UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="the consumption of the server (E4d, point 83)")
    parser.add_argument("--dir", type=Path, default=DIRECTORY)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("muestra", help="append one sample to the CSV of the UTC day")
    summary = commands.add_parser("resumen", help="summarize a period")
    summary.add_argument("--desde", type=_parse_instant, required=True)
    summary.add_argument("--hasta", type=_parse_instant, required=True)
    commands.add_parser("comprobar", help="the check of 04_verificar.sh")
    arguments = parser.parse_args(argv)
    now = datetime.now(UTC)
    if arguments.command == "muestra":
        rows = sample(Sources(), now)
        append(arguments.dir, rows)
        prune(arguments.dir, now.date())
        return 0
    if arguments.command == "resumen":
        start, end = arguments.desde, arguments.hasta
        paths = [p for d, p in files(arguments.dir) if start.date() <= d <= end.date()]
        rows = [r for r in read(paths) if start <= r.instante < end]
        print(report(summarize(rows), start, end), end="")
        return 0
    problems = check(arguments.dir, now)
    for problem in problems:
        print(f"FAIL {problem}")
    if not problems:
        print("OK   the newest sample of the consumption is fresh, and no file is too old")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
