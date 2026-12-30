"""The restore in PostgreSQL (02 §13.1, point 4, E4c-4a): the isolated cluster, and a day
loaded back from its Parquet with the fingerprints of its generation."""

from __future__ import annotations

import getpass
import shutil
import subprocess
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from kbot.archive import archiver
from kbot.backup import local
from kbot.restore import days, steps
from kbot.restore.cluster import BINDIR, Cluster

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
Partitions = Callable[[date, date], None]
SYMBOL = "RESTORE-USDT"


def _sealed_day(connect: Connect, partitions: Partitions, day: date) -> None:
    """A closed day with rows in four of its tables (depth, metrics with the real decimals of
    format 3, a snapshot with jsonb and flow minutes), sealed."""
    partitions(day, day)
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    with connect("kbot_ingest") as ingest:
        for i in range(3):
            ingest.execute(
                "INSERT INTO market.depth_slot_status (market, symbol, depth, slot_start, state,"
                " sequence, snapshot_age_ms) VALUES ('SPOT', %s, 5, %s, 'valida', %s, 0)",
                (SYMBOL, start + timedelta(seconds=10 * i), i + 1),
            )
        ingest.execute(
            "INSERT INTO market.depth_metrics (market, symbol, depth, slot_start, best_bid,"
            " best_ask, mid, spread, bid_levels, ask_levels, bid_quantity, ask_quantity,"
            " bid_notional, ask_notional, bid_notional_10bps, ask_notional_10bps,"
            " bid_notional_50bps, ask_notional_50bps, bid_deepest_price, ask_deepest_price)"
            " VALUES ('SPOT', %s, 5, %s, 100, 101, 100.50, 1, 1, 1, 2, 3, %s, %s,"
            " 0, 0, 0, 0, 100, 101)",
            (
                SYMBOL,
                start,
                Decimal("71399.54766000000000000000000000000"),
                Decimal("123456789012345678901234567890.5"),
            ),
        )
        ingest.execute(
            "INSERT INTO market.depth_snapshots (market, symbol, depth, minute_start, slot_start,"
            " sequence, published_at, received_at, bids, asks)"
            " VALUES ('SPOT', %s, 5, %s, %s, 1, %s, %s, %s, %s)",
            (
                SYMBOL,
                start,
                start,
                start + timedelta(seconds=1),
                start + timedelta(seconds=2),
                '[["100.50", "2"]]',
                '[["101", "3"]]',
            ),
        )
        for minute in range(2):
            ingest.execute(
                "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
                " flow_state, messages, anomalies, sequence_breaks, reconnections)"
                " VALUES ('SPOT', %s, 'obu5', %s, 'S1', 6, 0, 0, 0)",
                (SYMBOL, start + timedelta(minutes=minute)),
            )
    with connect("kbot_archive") as archive:
        assert archive.execute("SELECT market.seal_day(%s)", (day,)).fetchone() == (12,)


def _empty_day(connect: Connect, day: date) -> None:
    """The day as a restore finds it: its partitions exist, sealed and empty. A partition that
    a foreign key points at cannot be truncated, so the rows go with DELETE, the tables that
    reference before the referenced ones (a seal does not stop a DELETE)."""
    with connect("postgres") as admin:
        for table in reversed(days.LOAD_ORDER):
            admin.execute(
                sql.SQL("DELETE FROM market.{}").format(sql.Identifier(days.partition(table, day)))
            )


def test_the_load_order_puts_every_referenced_table_first(connect: Connect) -> None:
    with connect("postgres") as admin:
        edges = admin.execute(
            "SELECT DISTINCT c.relname, r.relname FROM pg_catalog.pg_constraint k"
            " JOIN pg_catalog.pg_class c ON c.oid = k.conrelid"
            " JOIN pg_catalog.pg_class r ON r.oid = k.confrelid"
            " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            " WHERE k.contype = 'f' AND n.nspname = 'market' AND NOT c.relispartition"
        ).fetchall()
    position = {table: i for i, table in enumerate(days.LOAD_ORDER)}
    assert set(days.LOAD_ORDER) == set(archiver.TABLES)
    checked = 0
    for referencing, referenced in edges:
        if referencing in position and referenced in position:
            assert position[referenced] < position[referencing], (referencing, referenced)
            checked += 1
    assert checked >= 5, "the twelve tables reference each other"


def test_a_day_comes_back_from_its_parquet_with_its_fingerprints(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    day = date(2017, 6, 12)
    _sealed_day(connect, partitions, day)
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    with connect("kbot_archive") as archive:
        expected = {
            name: (rows, fingerprint, tmp_path / path)
            for name, rows, fingerprint, path in archive.execute(
                "SELECT f.table_name, f.row_count, f.fingerprint, f.path"
                " FROM market.archive_files f JOIN market.archive_generations g"
                " ON g.generation_id = f.generation_id WHERE g.day = %s",
                (day,),
            ).fetchall()
        }
    assert sorted(expected) == sorted(archiver.TABLES)
    _empty_day(connect, day)
    with connect("postgres", autocommit=False) as admin:
        loaded = days.load_from_parquet(admin, day, {t: v[2] for t, v in expected.items()})
        admin.commit()
        for table, (rows, fingerprint, _) in expected.items():
            assert (loaded[table].rows, loaded[table].fingerprint) == (rows, fingerprint), table
        sealed = admin.execute(
            "SELECT count(*) FROM pg_catalog.pg_constraint WHERE conname LIKE %s"
            " AND NOT convalidated AND pg_get_constraintdef(oid) = 'CHECK (false) NOT VALID'",
            (f"%_p{day:%Y%m%d}_sellada",),
        ).fetchone()
        assert sealed == (12,), "the same twelve seals, still not validated"
        exact = admin.execute(
            "SELECT bid_notional::text, ask_notional::text, mid::text"
            " FROM market.depth_metrics WHERE symbol = %s",
            (SYMBOL,),
        ).fetchone()
        assert exact == (
            "71399.54766000000000000000000000000",
            "123456789012345678901234567890.5",
            "100.50",
        ), "format 3 keeps every digit and the scale"


def test_a_loading_that_fails_leaves_the_day_as_it_was(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    day = date(2017, 6, 13)
    _sealed_day(connect, partitions, day)
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    with connect("postgres") as admin:
        paths = dict(
            admin.execute(
                "SELECT f.table_name, f.path FROM market.archive_files f"
                " JOIN market.archive_generations g ON g.generation_id = f.generation_id"
                " WHERE g.day = %s",
                (day,),
            ).fetchall()
        )
    files = {t: tmp_path / p for t, p in paths.items()}
    files["candles"] = files["depth_metrics"]  # the wrong columns: the loading fails
    _empty_day(connect, day)
    with connect("postgres", autocommit=False) as admin:
        with pytest.raises(ValueError, match="columns"):
            days.load_from_parquet(admin, day, files)
        admin.rollback()
        rows = [days.fingerprint(admin, table, day).rows for table in days.LOAD_ORDER]
        sealed = admin.execute(
            "SELECT count(*) FROM pg_catalog.pg_constraint WHERE conname LIKE %s",
            (f"%_p{day:%Y%m%d}_sellada",),
        ).fetchone()
    assert rows == [0] * 12, "the tables loaded before the failure went with the rollback"
    assert sealed == (12,), "and the twelve seals are still there"
    files["candles"] = tmp_path / paths["candles"]
    with connect("postgres", autocommit=False) as admin:
        loaded = days.load_from_parquet(admin, day, files)
        admin.commit()
    assert loaded["depth_metrics"].rows == 1, "a later loading with the right files works"


@pytest.mark.skipif(not (BINDIR / "initdb").exists(), reason="needs the binaries of PostgreSQL 18")
def test_the_isolated_cluster_has_no_tcp_one_rule_and_the_locale_of_production(
    tmp_path: Path,
) -> None:
    user = getpass.getuser()  # peer: in the CI, the runner's own user plays kbot_restore
    cluster = Cluster(root=tmp_path / "restore", superuser=user, port=5499)
    (tmp_path / "restore").mkdir()
    cluster.create()
    try:
        with psycopg.connect(cluster.dsn("postgres"), autocommit=True) as conn:
            assert conn.execute("SHOW listen_addresses").fetchone() == ("",)
            assert conn.execute("SHOW port").fetchone() == ("5499",)
            assert conn.execute("SHOW max_locks_per_transaction").fetchone() == ("256",)
            rules = conn.execute(
                "SELECT type, database, user_name, auth_method FROM pg_hba_file_rules"
            ).fetchall()
            assert rules == [("local", ["all"], [user], "peer")]
            locale = conn.execute(
                "SELECT datlocprovider, datcollate, datctype, pg_encoding_to_char(encoding)"
                " FROM pg_database WHERE datname = 'template1'"
            ).fetchone()
            assert locale == ("c", "C.UTF-8", "C.UTF-8", "UTF8")
    finally:
        cluster.destroy()
    assert not cluster.data.exists() and not cluster.socket.exists()


@pytest.mark.skipif(not (BINDIR / "initdb").exists(), reason="needs the binaries of PostgreSQL 18")
def test_the_real_global_objects_load_in_the_isolated_cluster(pghost: str, tmp_path: Path) -> None:
    """The copy of the global objects as pg_dumpall writes it, with the membership production
    grants as postgres (roles.sql), loads in a cluster whose bootstrap superuser is another
    role. Loaded as it is, it fails as it did in the first integral restore (7 Dec 2026)."""
    dumped = subprocess.run(
        [str(BINDIR / "pg_dumpall"), "--globals-only", f"--host={pghost}", "--username=postgres"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "GRANT pg_read_all_data TO kbot_backup" in dumped and "GRANTED BY postgres" in dumped
    globals_sql = tmp_path / "globales.volcado"
    globals_sql.write_text(dumped, encoding="utf-8")
    inputs = steps.Inputs(
        kind="integral",
        hot=tmp_path / "sin-uso.dump",
        manifest={},
        roles_sql=ROLES,
        catalog_json=CATALOG,
        allowed_grants=[],
        globals_sql=globals_sql,
    )
    cluster = _cluster(tmp_path, 5493)

    def connect_to(dbname: str) -> psycopg.Connection:
        return psycopg.connect(cluster.dsn(dbname), autocommit=True)

    try:
        cluster.create()
        with pytest.raises(RuntimeError, match="ADMIN option"):
            steps._psql(cluster, "postgres", ["-f", str(globals_sql)])
        cluster.destroy()
        cluster.create()
        steps._roles(cluster, connect_to, inputs)
        with connect_to("postgres") as conn:
            member = conn.execute(
                "SELECT pg_has_role('kbot_backup', 'pg_read_all_data', 'MEMBER')"
            ).fetchone()
            superuser = conn.execute(
                "SELECT rolsuper, rolcanlogin FROM pg_roles WHERE rolname = 'postgres'"
            ).fetchone()
        assert member == (True,) and superuser == (True, True)
    finally:
        cluster.destroy()


# The whole restore, with a real hot copy of the database of the CI (E4c-4a, point 8).

NOW = datetime(2026, 11, 17, 10, 40, tzinfo=UTC)
ROLES = Path(__file__).resolve().parents[2] / "sql" / "roles.sql"
CATALOG = Path(__file__).resolve().parents[2] / "sql" / "security_definer_catalog.json"


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        pytest.fail(f"{name} is required by the restore tests (installed in the CI)")
    return path


def _identity(tmp_path: Path) -> tuple[Path, Path]:
    """Two throwaway identities, never the owner's, as every copy needs a principal and a
    recovery recipient; the first one decrypts. Returns it and the recipients file."""
    keys = tmp_path / "keys"
    keys.mkdir()
    public = []
    for name in ("principal", "recovery"):
        identity = keys / f"{name}.txt"
        subprocess.run([_tool("age-keygen"), "-o", str(identity)], check=True, capture_output=True)
        public.append(
            next(
                x.split(": ")[1]
                for x in identity.read_text(encoding="utf-8").splitlines()
                if x.startswith("# public key: ")
            )
        )
    recipients = keys / "recipients.txt"
    recipients.write_text("\n".join(public) + "\n", encoding="utf-8")
    return keys / "principal.txt", recipients


def _plain(identity: Path, copy: local.Copy, out: Path) -> Path:
    subprocess.run(
        [
            _tool("age"),
            "--decrypt",
            "-i",
            str(identity),
            "-o",
            str(out),
            str(copy.path / local.DUMP),
        ],
        check=True,
        capture_output=True,
    )
    return out


def _dependency(copy: local.Copy) -> dict[str, str]:
    return {
        "copia": copy.path.name,
        "objeto": f"dia/{copy.path.name}/volcado.age",
        "sha256": copy.manifest["volcado"]["sha256_cifrado"],
        "objeto_manifiesto": f"dia/{copy.path.name}/manifiesto.json",
        "sha256_manifiesto": local.sha256_file(copy.path / local.MANIFEST),
        "verificada": NOW.isoformat(),
    }


Case = Callable[[date], tuple[steps.Inputs, list[date]]]


@pytest.fixture
def restore_case(
    connect: Connect, partitions: Partitions, pghost: str, tmp_path: Path
) -> Iterator[Case]:
    """A hot copy that leaves out four sealed days from ``first``: two with a generation (one
    to load from its Parquet, one from its day copy) and two sealed after the archive ran,
    without a generation, that only their day copies can bring back (E4C4-01). Each test
    takes days of its own, because a day is sealed once. The base has a margin tier without
    ceiling, as Kraken's (F5K1-13)."""
    with connect("postgres") as admin:
        admin.execute(
            "INSERT INTO market.risk_tiers (market, symbol, observed_at, level, min_risk_limit,"
            " max_risk_limit, max_leverage, initial_margin, maintain_margin) VALUES"
            " ('FUTURES', 'PFSINTECHOUSD', '2015-01-01T00:00Z', 1, 0, 'Infinity', 10, 0.1, 0.05)"
        )

    def make(first: date) -> tuple[steps.Inputs, list[date]]:
        return _case(connect, partitions, pghost, tmp_path, first)

    yield make
    with connect("postgres") as admin:
        admin.execute("DELETE FROM market.risk_tiers WHERE symbol = 'PFSINTECHOUSD'")


def _archive(connect: Connect, root: Path, wanted: list[date]) -> None:
    """Archives the pending days. A day that another test sealed and whose partitions it
    already dropped fails, and does not concern this test; the days it wants must not."""
    try:
        archiver.archive_pending(lambda: connect("kbot_archive"), root)
    except archiver.DaysNotArchived as error:
        assert not set(error.failed) & set(wanted), error


def _retired_day(connect: Connect, partitions: Partitions, root: Path, day: date) -> str:
    """A day archived, made eligible with its external copy current and retired, as
    kbot_retire («E4c-4b», point 6): a copy made after it lists it in dias_retirados."""
    _sealed_day(connect, partitions, day)
    _archive(connect, root, [day])
    with connect("kbot_archive") as archive:
        row = archive.execute(
            "SELECT generation_id FROM market.archive_generations WHERE day = %s", (day,)
        ).fetchone()
        assert row is not None
        generation = str(row[0])
        archive.execute(
            "INSERT INTO market.archive_generation_states (generation_id, state)"
            " VALUES (%s, 'verificado_fuera')",
            (generation,),
        )
        archive.execute(
            "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
            " VALUES (%s, true, 1)",
            (generation,),
        )
        archive.execute(
            "SELECT market.make_eligible(%s, %s, %s)", (generation, f"r-{day}", "a" * 64)
        )
    with connect("kbot_retire") as retirer:
        done = retirer.execute("SELECT market.retire_day(%s, %s)", (day, generation))
        assert done.fetchone() == (12,)
    return generation


def _case(
    connect: Connect, partitions: Partitions, pghost: str, tmp_path: Path, first: date
) -> tuple[steps.Inputs, list[date]]:
    identity, recipients = _identity(tmp_path)
    copies, archive = tmp_path / "copias", tmp_path / "archivo"
    copies.mkdir()
    archive.mkdir()
    dsn = f"host={pghost} dbname=kbot user=kbot_backup"
    with_generation = [first, first + timedelta(days=1)]
    without = [first + timedelta(days=2), first + timedelta(days=3)]
    retired = _retired_day(connect, partitions, archive, first - timedelta(days=1))
    for day in with_generation:
        _sealed_day(connect, partitions, day)
    _archive(connect, archive, with_generation)
    for day in without:
        _sealed_day(connect, partitions, day)
    day_copies = {
        day: local.sealed_day_copy(copies, recipients, day, now=NOW, dsn=dsn)
        for day in with_generation + without
    }
    hot = local.hot_copy(
        copies,
        recipients,
        now=NOW,
        dsn=dsn,
        omit={day: _dependency(copy) for day, copy in day_copies.items()},
        listing="L1",
    )
    # Archived only now, so that the hot copy pins no generation for them, and so that no
    # day of this test stays pending for the next ones.
    later = tmp_path / "archivo-despues"
    later.mkdir()
    _archive(connect, later, without)
    generations = {
        date.fromisoformat(e["dia"]): e["generacion"] for e in hot.manifest["dias_excluidos"]
    }
    assert [generations[d] is None for d in with_generation + without] == [False, False, True, True]
    assert {"dia": (first - timedelta(days=1)).isoformat(), "generacion": retired} in (
        hot.manifest["dias_retirados"]
    )
    delivered = with_generation[1:] + without  # the first day comes back from its Parquet
    inputs = steps.Inputs(
        kind="ensayo",
        hot=_plain(identity, hot, tmp_path / "hot.dump"),
        manifest=hot.manifest,
        roles_sql=ROLES,
        catalog_json=CATALOG,
        allowed_grants=policy_grants(),
        day_copies={
            day: steps.DayCopy(
                _plain(identity, day_copies[day], tmp_path / f"{day}.dump"),
                day_copies[day].manifest,
            )
            for day in delivered
        },
        parquet={
            generations[day]: archive / f"market/{day.isoformat()}/g{generations[day]}"
            for day in with_generation
        },
    )
    return inputs, with_generation + without


def policy_grants() -> list:
    from tools.grant_policy import ALLOWED_GRANTS

    return [(g.role, g.privilege, g.kind, g.target) for g in ALLOWED_GRANTS]


def _cluster(tmp_path: Path, port: int) -> Cluster:
    root = tmp_path / "restore"
    root.mkdir()
    return Cluster(root=root, superuser=getpass.getuser(), port=port)


@pytest.mark.skipif(not (BINDIR / "initdb").exists(), reason="needs the binaries of PostgreSQL 18")
def _catalog_rows(conn: psycopg.Connection) -> list[str]:
    rows = []
    for number, query in enumerate(local._CATALOG_QUERIES):
        for row in conn.execute(local._over_user_schemas(query)).fetchall():
            rows.append(f"{number} {list(row)}")
    return rows


def _catalog_difference(cluster: Cluster, main: psycopg.Connection) -> str:
    """What differs between the catalog of the database of the CI and the restored one, to
    tell why step 4 failed."""
    cluster.start()
    with psycopg.connect(cluster.dsn(), autocommit=True) as restored:
        here, there = set(_catalog_rows(main)), set(_catalog_rows(restored))
    lines = [f"- {r[:300]}" for r in sorted(here - there)[:15]]
    lines += [f"+ {r[:300]}" for r in sorted(there - here)[:15]]
    return "\n".join(lines) or "the same rows: the order or the encoding differs"


def test_a_hot_copy_restores_complete_from_parquet_and_from_its_day_copies(
    restore_case: Case, connect: Connect, tmp_path: Path
) -> None:
    inputs, case_days = restore_case(date(2016, 3, 1))
    cluster = _cluster(tmp_path, 5497)
    work = tmp_path / "trabajo"
    work.mkdir()
    try:
        result = steps.run(cluster, inputs, work, floor=0)
        if result.get("error", {}).get("paso") == 4:
            with connect("postgres") as main:
                difference = _catalog_difference(cluster, main)
            pytest.fail(f"the catalogs differ:\n{difference}")
    finally:
        cluster.destroy()
    assert result.get("error") is None, result.get("error")
    assert result["estado"] == "completa"
    assert inputs.manifest["tablas"]["market.risk_tiers"]["filas"] > 0, "F5K1-13"
    # The retired days of the copy (this case's and any other test's) are retirado, with
    # their generations, and nothing of them was restored (E4C4-21).
    retired = {e["dia"]: e["generacion"] for e in inputs.manifest["dias_retirados"]}
    assert (case_days[0] - timedelta(days=1)).isoformat() in retired
    assert {
        day: state["generacion"]
        for day, state in result["dias"].items()
        if state["estado"] == "retirado"
    } == retired
    sources = {
        day: state.get("fuente")
        for day, state in result["dias"].items()
        if state["estado"] != "retirado"
    }
    assert sources == {
        case_days[0].isoformat(): "parquet",
        case_days[1].isoformat(): "copia_de_dia",
        case_days[2].isoformat(): "copia_de_dia",
        case_days[3].isoformat(): "copia_de_dia",
    }
    assert [s["estado"] for s in result["pasos"]] == ["bien"] * 9 + ["no_aplica"]


@pytest.mark.skipif(not (BINDIR / "initdb").exists(), reason="needs the binaries of PostgreSQL 18")
def test_a_restore_by_sample_is_partial_and_never_complete(
    restore_case: Case, tmp_path: Path
) -> None:
    inputs, case_days = restore_case(date(2016, 4, 1))
    inputs.sample = True
    inputs.day_copies.pop(case_days[2])  # a day without generation and without its copy
    cluster = _cluster(tmp_path, 5496)
    work = tmp_path / "trabajo"
    work.mkdir()
    try:
        result = steps.run(cluster, inputs, work, floor=0)
    finally:
        cluster.destroy()
    assert result.get("error") is None, result.get("error")
    assert result["estado"] == "parcial"
    assert result["dias"][case_days[2].isoformat()]["estado"] == "sin_comprobar"


@pytest.mark.skipif(not (BINDIR / "initdb").exists(), reason="needs the binaries of PostgreSQL 18")
def test_a_parquet_file_that_is_not_the_archived_one_stops_the_restore_before_reading_it(
    restore_case: Case, tmp_path: Path
) -> None:
    inputs, case_days = restore_case(date(2016, 5, 1))
    entry = next(
        e for e in inputs.manifest["dias_excluidos"] if e["dia"] == case_days[0].isoformat()
    )
    generation = entry["generacion"]
    changed = tmp_path / "cambiado"
    shutil.copytree(inputs.parquet[generation], changed)
    target = changed / "depth_metrics.parquet"
    data = bytearray(target.read_bytes())
    data[-20] ^= 1  # one bit of the footer
    target.write_bytes(bytes(data))
    inputs.parquet[generation] = changed
    cluster = _cluster(tmp_path, 5495)
    work = tmp_path / "trabajo"
    work.mkdir()
    try:
        result = steps.run(cluster, inputs, work, floor=0)
    finally:
        cluster.destroy()
    assert result["estado"] == "fallida"
    assert result["error"]["paso"] == 3
    assert "depth_metrics is not the archived file" in result["error"]["mensaje"]


@pytest.mark.skipif(not (BINDIR / "initdb").exists(), reason="needs the binaries of PostgreSQL 18")
def test_the_rehearsal_copy_restores_by_sample_and_ends_partial(
    connect: Connect, partitions: Partitions, pghost: str, tmp_path: Path
) -> None:
    """The copies of the monthly rehearsal (E4c-4a, point 5): for test identities only, the
    days with a generation and a day copy in production left out, the newest of them with a
    day copy of its own, restored by sample with the ten steps: partial, never complete."""
    identity, recipients = _identity(tmp_path)
    production, rehearsal, archive = tmp_path / "copias", tmp_path / "ensayo", tmp_path / "archivo"
    for directory in (production, rehearsal, archive):
        directory.mkdir()
    dsn = f"host={pghost} dbname=kbot user=kbot_backup"
    first, second = date(2016, 6, 1), date(2016, 6, 2)
    for day in (first, second):
        _sealed_day(connect, partitions, day)
    _archive(connect, archive, [first, second])
    for day in (first, second):
        local.sealed_day_copy(production, recipients, day, now=NOW, dsn=dsn)
    hot, own = local.rehearsal_copy(rehearsal, recipients, now=NOW, production=production, dsn=dsn)
    assert hot.path.name.startswith(local.REHEARSAL_PREFIX) and hot.manifest["clase"] == "ensayo"
    assert own is not None and own.path.parent == rehearsal
    left_out = {e["dia"]: e for e in hot.manifest["dias_excluidos"]}
    assert {first.isoformat(), second.isoformat()} <= set(left_out)
    newest = max(date.fromisoformat(d) for d in left_out)
    assert (
        left_out[newest.isoformat()]["copia_de_dia"]["sha256"]
        == own.manifest["volcado"]["sha256_cifrado"]
    ), "the hot copy fixes the day copy of the rehearsal"
    inputs = steps.Inputs(
        kind="ensayo",
        hot=_plain(identity, hot, tmp_path / "ensayo.dump"),
        manifest=hot.manifest,
        roles_sql=ROLES,
        catalog_json=CATALOG,
        allowed_grants=policy_grants(),
        day_copies={
            newest: steps.DayCopy(_plain(identity, own, tmp_path / "dia.dump"), own.manifest)
        },
        parquet={
            e["generacion"]: archive / f"market/{e['dia']}/g{e['generacion']}"
            for e in left_out.values()
            if e["generacion"] and (archive / f"market/{e['dia']}/g{e['generacion']}").is_dir()
        },
        sample=True,
    )
    cluster = _cluster(tmp_path, 5494)
    work = tmp_path / "trabajo"
    work.mkdir()
    try:
        result = steps.run(cluster, inputs, work, floor=0)
    finally:
        cluster.destroy()
    assert result.get("error") is None, result.get("error")
    assert result["estado"] == "parcial"
    assert result["dias"][newest.isoformat()]["fuente"] == "copia_de_dia"
