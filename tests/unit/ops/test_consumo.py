"""The consumption sampler of E4d (02 §13.1, point 5; point 83, F2-A12), on fake trees."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from kbot.ops import consumo
from kbot.ops.consumo import MACHINE, Row, Sources

T0 = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)

STAT = "cpu  100 10 50 1000 40 0 5 3 7 0\ncpu0 1 2 3 4 5 6 7 8 9 0\n"
MEMINFO = (
    "MemTotal:       1000 kB\n"
    "MemFree:         100 kB\n"
    "MemAvailable:    600 kB\n"
    "Cached:          300 kB\n"
    "Shmem:           200 kB\n"
)
DISKSTATS = (
    "   8       0 sda 1 2 3 4 5 6 7 8 0 1 2\n   8      16 sdb 10 20 1000 40 50 60 2000 80 0 1 2\n"
)
NETDEV = (
    "Inter-|   Receive                            |  Transmit\n"
    " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets\n"
    "    lo: 999 1 0 0 0 0 0 0 999 1 0 0 0 0 0 0\n"
    "enp0s6: 5000 10 0 0 0 0 0 0 7000 20 0 0 0 0 0 0\n"
)


def _tree(root: Path, ingest_usage: int = 1_000_000, peak: bool = True) -> Sources:
    proc = root / "proc"
    (proc / "pressure").mkdir(parents=True, exist_ok=True)
    (proc / "net").mkdir(exist_ok=True)
    (proc / "stat").write_text(STAT, encoding="ascii")
    (proc / "meminfo").write_text(MEMINFO, encoding="ascii")
    (proc / "loadavg").write_text("0.36 0.47 0.48 1/300 1234\n", encoding="ascii")
    for resource, avg in (("cpu", "0.02"), ("memory", "1.50"), ("io", "0.00")):
        (proc / "pressure" / resource).write_text(
            f"some avg10=0.00 avg60={avg} avg300=0.16 total=5\n"
            "full avg10=0 avg60=0 avg300=0 total=0\n",
            encoding="ascii",
        )
    (proc / "diskstats").write_text(DISKSTATS, encoding="ascii")
    (proc / "net" / "dev").write_text(NETDEV, encoding="ascii")
    ingest = root / "cgroup" / "system.slice" / "svc-ingest.service"
    ingest.mkdir(parents=True, exist_ok=True)
    (ingest / "cpu.stat").write_text(
        f"usage_usec {ingest_usage}\nuser_usec 1\nsystem_usec 2\n", encoding="ascii"
    )
    (ingest / "memory.current").write_text("500000\n", encoding="ascii")
    if peak:
        (ingest / "memory.peak").write_text("900000\n", encoding="ascii")
    return Sources(
        proc=proc,
        cgroup=root / "cgroup",
        data="/srv/kbot",
        free=lambda path: (100, 200) if path == "/" else (300, 400),
        device=lambda path: (8, 16),
    )


def _values(rows: list[Row]) -> dict[tuple[str, str], int]:
    return {(row.ambito, row.medida): row.valor for row in rows}


def test_a_sample_reads_the_units_that_exist_and_the_machine(tmp_path: Path) -> None:
    rows = consumo.sample(_tree(tmp_path), T0.replace(microsecond=123))
    values = _values(rows)
    assert {row.instante for row in rows} == {T0}
    assert values[("svc-ingest", "activo")] == 1
    assert values[("svc-ingest", "cpu_usec")] == 1_000_000
    assert values[("svc-ingest", "memoria")] == 500_000
    assert values[("svc-ingest", "memoria_pico")] == 900_000
    # A unit without a cgroup now: activo 0 and nothing else.
    assert values[("postgresql", "activo")] == 0
    assert ("postgresql", "cpu_usec") not in values
    # The eight first counters of /proc/stat; idle with iowait; steal apart.
    assert values[(MACHINE, "cpu_ticks")] == 100 + 10 + 50 + 1000 + 40 + 0 + 5 + 3
    assert values[(MACHINE, "cpu_ticks_inactiva")] == 1040
    assert values[(MACHINE, "cpu_ticks_robada")] == 3
    assert values[(MACHINE, "memoria_total")] == 1000 * 1024
    assert values[(MACHINE, "memoria_disponible")] == 600 * 1024
    assert values[(MACHINE, "memoria_cache")] == 300 * 1024
    assert values[(MACHINE, "memoria_compartida")] == 200 * 1024
    assert values[(MACHINE, "carga_1m_centesimas")] == 36
    assert values[(MACHINE, "presion_memory_centesimas")] == 150
    # The disk of /srv/kbot (8:16), in sectors of 512 bytes; the network without lo.
    assert values[(MACHINE, "disco_leidos_bytes")] == 1000 * 512
    assert values[(MACHINE, "disco_escritos_bytes")] == 2000 * 512
    assert values[(MACHINE, "red_recibidos_bytes")] == 5000
    assert values[(MACHINE, "red_enviados_bytes")] == 7000
    assert values[(MACHINE, "libre_raiz_bytes")] == 100
    assert values[(MACHINE, "total_datos_bytes")] == 400


def test_a_unit_without_memory_peak_still_gives_its_cpu_and_memory(tmp_path: Path) -> None:
    values = _values(consumo.sample(_tree(tmp_path, peak=False), T0))
    assert values[("svc-ingest", "memoria")] == 500_000
    assert ("svc-ingest", "memoria_pico") not in values


def test_samples_append_to_the_file_of_their_day_with_one_header(tmp_path: Path) -> None:
    sources = _tree(tmp_path / "tree")
    out = tmp_path / "log"
    out.mkdir()
    first = consumo.sample(sources, T0)
    second = consumo.sample(sources, T0 + timedelta(minutes=5))
    path = consumo.append(out, first)
    assert consumo.append(out, second) == path
    assert path.name == "consumo-2026-12-04.csv"
    text = path.read_text(encoding="ascii")
    assert text.count(consumo.HEADER) == 1 and text.startswith(consumo.HEADER)
    assert list(consumo.read([path])) == first + second
    # The next UTC day goes to its own file.
    late = consumo.sample(sources, datetime(2026, 12, 5, 0, 0, tzinfo=UTC))
    assert consumo.append(out, late).name == "consumo-2026-12-05.csv"


def test_a_reader_skips_an_incomplete_last_line(tmp_path: Path) -> None:
    path = tmp_path / "consumo-2026-12-04.csv"
    path.write_text(
        consumo.HEADER
        + "2026-12-04T10:00:00+00:00,maquina,cpu_ticks,10\n"
        + "2026-12-04T10:05:00+00:00,maquina,cpu_ti",
        encoding="ascii",
    )
    assert list(consumo.read([path])) == [Row(T0, MACHINE, "cpu_ticks", 10)]


def test_prune_removes_only_the_files_older_than_35_days(tmp_path: Path) -> None:
    today = date(2026, 12, 4)
    for day in (today - timedelta(days=36), today - timedelta(days=35), today):
        (tmp_path / f"consumo-{day.isoformat()}.csv").write_text("", encoding="ascii")
    (tmp_path / "otra-cosa.csv").write_text("", encoding="ascii")
    removed = consumo.prune(tmp_path, today)
    assert [p.name for p in removed] == ["consumo-2026-10-29.csv"]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "consumo-2026-10-30.csv",
        "consumo-2026-12-04.csv",
        "otra-cosa.csv",
    ]


def _rows(instant: datetime, **values: int) -> list[Row]:
    rows = [Row(instant, "svc-ingest", "activo", 1)]
    if "usage" in values:
        rows.append(Row(instant, "svc-ingest", "cpu_usec", values["usage"]))
    rows += [
        Row(instant, MACHINE, "cpu_ticks", values["total"]),
        Row(instant, MACHINE, "cpu_ticks_inactiva", values["idle"]),
        Row(instant, MACHINE, "memoria_total", 1000),
        Row(instant, MACHINE, "memoria_disponible", values.get("available", 600)),
    ]
    return rows


def test_the_summary_takes_the_cpu_from_the_counters_and_skips_a_restart() -> None:
    rows = (
        _rows(T0, usage=1_000_000, total=1000, idle=900)
        # 300 s later: 30 s of CPU, 10 % of one core; the machine, 25 % busy.
        + _rows(T0 + timedelta(minutes=5), usage=31_000_000, total=1400, idle=1200, available=400)
        # A restart: the counter goes down, and that interval does not count.
        + _rows(T0 + timedelta(minutes=10), usage=500_000, total=1800, idle=1500)
    )
    scopes = consumo.summarize(rows)
    assert scopes["svc-ingest"].cpu == [pytest.approx(10.0)]
    assert scopes["svc-ingest"].muestras == 3
    assert scopes[MACHINE].cpu == [pytest.approx(25.0), pytest.approx(25.0)]
    assert max(scopes[MACHINE].memoria) == 600
    text = consumo.report(scopes, T0, T0 + timedelta(minutes=15))
    assert "svc-ingest; 3; 10.0 y 10.0" in text


def test_the_check_wants_a_fresh_sample_and_no_old_file(tmp_path: Path) -> None:
    out = tmp_path / "log"
    out.mkdir()
    sources = _tree(tmp_path / "tree")
    consumo.append(out, consumo.sample(sources, T0))
    assert consumo.check(out, T0 + timedelta(minutes=14)) == []
    stale = consumo.check(out, T0 + timedelta(minutes=16))
    assert len(stale) == 1 and "newest sample" in stale[0]
    (out / "consumo-2026-10-01.csv").write_text("", encoding="ascii")
    assert any("older than 35 days" in p for p in consumo.check(out, T0))
    assert consumo.check(tmp_path / "missing", T0) == [f"no sample in {tmp_path / 'missing'}"]


def test_the_command_line_summarizes_and_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "log"
    out.mkdir()
    sources = _tree(tmp_path / "tree")
    consumo.append(out, consumo.sample(sources, T0))
    code = consumo.main(
        ["--dir", str(out), "resumen", "--desde", "2026-12-04T00:00", "--hasta", "2026-12-05T00:00"]
    )
    assert code == 0
    assert "svc-ingest; 1;" in capsys.readouterr().out
    # The check reads the real clock: a sample from an hour ago is stale.
    stale = tmp_path / "stale"
    stale.mkdir()
    consumo.append(stale, consumo.sample(sources, datetime.now(UTC) - timedelta(hours=1)))
    assert consumo.main(["--dir", str(stale), "comprobar"]) == 1
    assert "FAIL the newest sample" in capsys.readouterr().out


def test_the_cpu_mean_weighs_each_interval_by_its_length() -> None:
    """E4D-04: 5 minutes at 0 % and 15 at 100 % are 75 % of the period, not 50 %."""
    rows = (
        _rows(T0, usage=0, total=1000, idle=900)
        + _rows(T0 + timedelta(minutes=5), usage=0, total=1400, idle=1200)
        + _rows(T0 + timedelta(minutes=20), usage=900_000_000, total=1800, idle=1500)
    )
    scope = consumo.summarize(rows)["svc-ingest"]
    assert scope.cpu == [0.0, 100.0] and scope.cpu_segundos == [300.0, 900.0]
    assert consumo.weighted_mean(scope) == 75.0
    text = consumo.report(consumo.summarize(rows), T0, T0 + timedelta(minutes=20))
    assert "svc-ingest; 3; 75.0 y 100.0" in text
