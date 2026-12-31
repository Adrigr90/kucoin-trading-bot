"""The local backups against PostgreSQL (02 §13.1, point 4; stage E4c-1).

As kbot_backup, through the peer map of the CI, and with two throwaway test identities,
never the owner's keys:

* the hot copy reads one snapshot: a row inserted after it is neither counted nor dumped;
  only the encrypted dump stays, it decrypts with either identity to the plain dump whose
  SHA-256 the manifest and the register keep, and pg_restore reads it;
* the copy of a sealed day carries its twelve partitions with the same counts and
  fingerprints as the archive generation of the same day;
* a copy that fails leaves nothing on the disk, not even the plain dump;
* the global objects, as postgres, decrypt to the roles of the cluster.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from kbot.archive import archiver
from kbot.backup import local
from kbot.db.roles import DATABASE
from kbot.restore import politica

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
Partitions = Callable[[date, date], None]
NOW = datetime(2026, 11, 17, 10, 40, tzinfo=UTC)
SEALED_DAY = date(2015, 3, 14)
SYMBOL = "BACKUP-USDT"


def tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        pytest.fail(f"{name} is required by the backup tests (installed in the CI)")
    return path


@pytest.fixture
def identities(tmp_path: Path) -> tuple[list[Path], Path]:
    """Two throwaway identities and the recipients file of their public keys."""
    keys = tmp_path / "keys"
    keys.mkdir()
    identities, public = [], []
    for name in ("principal", "recovery"):
        identity = keys / f"{name}.txt"
        subprocess.run([tool("age-keygen"), "-o", str(identity)], check=True, capture_output=True)
        lines = identity.read_text(encoding="utf-8").splitlines()
        public.append(next(x for x in lines if x.startswith("# public key: ")).split(": ")[1])
        identities.append(identity)
    recipients = keys / "recipients.txt"
    recipients.write_text("\n".join(public) + "\n", encoding="utf-8")
    return identities, recipients


@pytest.fixture
def dsn(pghost: str) -> str:
    return f"host={pghost} dbname={DATABASE} user=kbot_backup"


def decrypt(identity: Path, encrypted: Path, out: Path) -> Path:
    subprocess.run(
        [tool("age"), "--decrypt", "-i", str(identity), "-o", str(out), str(encrypted)],
        check=True,
        capture_output=True,
    )
    return out


def restore_listing(plain: Path) -> str:
    done = subprocess.run(
        [tool("pg_restore"), "--list", str(plain)], check=True, capture_output=True, text=True
    )
    return done.stdout


def test_the_hot_copy_is_one_snapshot_and_only_its_encrypted_dump_stays(
    connect: Connect, dsn: str, identities: tuple[list[Path], Path], tmp_path: Path
) -> None:
    keys, recipients = identities
    directory = tmp_path / "copias"
    directory.mkdir()
    symbol = f"BACKUP-{uuid.uuid4().hex[:8]}"
    with connect("kbot_backup") as backup:
        row = backup.execute("SELECT count(*) FROM market.data_gaps").fetchone()
    before = row[0] if row else 0

    def insert_after_the_snapshot() -> None:
        with connect("kbot_ingest") as ingest:
            ingest.execute(
                "INSERT INTO market.data_gaps (market, channel, symbol, start_at, end_at, cause)"
                " VALUES ('SPOT', 'trade', %s, %s, %s, 'desconexion')",
                (symbol, datetime(2016, 1, 1, tzinfo=UTC), datetime(2016, 1, 1, 0, 1, tzinfo=UTC)),
            )

    try:
        copy = local.hot_copy(
            directory, recipients, now=NOW, dsn=dsn, before_dump=insert_after_the_snapshot
        )
        assert copy.path.name == "caliente-20261117T104000Z"
        assert sorted(p.name for p in copy.path.iterdir()) == sorted([local.DUMP, local.MANIFEST])
        assert not list(directory.rglob("volcado.dump")), "a plain dump stayed on the disk"
        manifest = json.loads((copy.path / local.MANIFEST).read_text(encoding="utf-8"))
        assert manifest == copy.manifest
        assert manifest["clase"] == "caliente" and manifest["dias_excluidos"] == []
        gaps = manifest["tablas"]["market.data_gaps"]
        assert gaps["filas"] == before  # not the late row (E4c1-02: rows and fingerprint)
        assert gaps["modo"] == "incluido" and len(gaps["huella"]) == 64
        assert gaps["origen"] == "instantanea"
        fixed = manifest["versiones"]  # 02 §10.1
        assert str(fixed["postgresql"]).startswith("18") and "pg_dump" in fixed["pg_dump"]
        assert fixed["alembic"] == [politica.CURRENT] and fixed["arquitectura"] and fixed["sistema"]
        assert isinstance(fixed["extensiones"], dict)
        dump = manifest["volcado"]
        assert local.sha256_file(copy.path / local.DUMP) == dump["sha256_cifrado"]
        for n, identity in enumerate(keys):  # the principal key and the recovery key
            plain = decrypt(identity, copy.path / local.DUMP, tmp_path / f"plain{n}.dump")
            assert local.sha256_file(plain) == dump["sha256_claro"]
        assert "TABLE DATA market data_gaps" in restore_listing(plain)
        rows = subprocess.run(
            [tool("pg_restore"), "--data-only", "--table=data_gaps", "--file=-", str(plain)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert symbol not in rows, "a row written after the snapshot is in the dump"
        register = (directory / local.REGISTER).read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["copia"] for line in register] == [copy.path.name]
        assert json.loads(register[0])["sha256_claro"] == dump["sha256_claro"]
    finally:
        with connect("postgres") as admin:
            admin.execute("DELETE FROM market.data_gaps WHERE symbol = %s", (symbol,))


def sealed_day(connect: Connect, partitions: Partitions, day: date) -> None:
    """A closed day with rows in four of its tables, sealed (as in test_archive.py)."""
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
            " VALUES ('SPOT', %s, 5, %s, 100, 101, 100.5, 1, 1, 1, 2, 3, 200, 303,"
            " 0, 0, 0, 0, 100, 101)",
            (SYMBOL, start),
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
                '[["100", "2"]]',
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


def test_a_sealed_day_copy_holds_its_partitions_with_the_fingerprints_of_its_archive(
    connect: Connect,
    partitions: Partitions,
    dsn: str,
    identities: tuple[list[Path], Path],
    tmp_path: Path,
) -> None:
    keys, recipients = identities
    directory = tmp_path / "copias"
    directory.mkdir()
    sealed_day(connect, partitions, SEALED_DAY)
    assert SEALED_DAY in local.pending_sealed_days(directory, set(), dsn)
    copy = local.sealed_day_copy(directory, recipients, SEALED_DAY, now=NOW, dsn=dsn)
    assert copy.path.name == "dia-2015-03-14"
    assert SEALED_DAY not in local.pending_sealed_days(directory, set(), dsn)
    assert SEALED_DAY not in local.pending_sealed_days(directory, {SEALED_DAY}, dsn)
    manifest = copy.manifest
    assert [p["tabla"] for p in manifest["particiones"]] == list(archiver.TABLES)
    root = tmp_path / "archivo"
    root.mkdir()
    archiver.archive_pending(lambda: connect("kbot_archive"), root)
    with connect("kbot_archive") as archive:
        files = archive.execute(
            "SELECT f.table_name, f.row_count, f.fingerprint FROM market.archive_files f"
            " WHERE f.day = %s",
            (SEALED_DAY,),
        ).fetchall()
    assert len(files) == len(archiver.TABLES)
    archived = {name: (rows, fingerprint) for name, rows, fingerprint in files}
    copied = {p["tabla"]: (p["filas"], p["huella"]) for p in manifest["particiones"]}
    assert copied == archived
    assert copied["depth_slot_status"][0] == 3 and copied["candles"][0] == 0
    plain = decrypt(keys[0], copy.path / local.DUMP, tmp_path / "day.dump")
    assert local.sha256_file(plain) == manifest["volcado"]["sha256_claro"]
    listing = restore_listing(plain)
    for name in archiver.TABLES:
        assert f"TABLE DATA market {name}_p20150314" in listing, name
    definitions = [
        x for x in listing.splitlines() if " TABLE market " in x and "TABLE DATA" not in x
    ]
    assert definitions == [], "a copy of a sealed day carries data only"
    # The hot copy reuses the fingerprints of the sealed day, after counting it again in
    # its own snapshot (E4c1-02).
    hot = local.hot_copy(directory, recipients, now=NOW, dsn=dsn)
    for partition in manifest["particiones"]:
        assert hot.manifest["tablas"][partition["particion"]] == {
            "modo": "incluido",
            "filas": partition["filas"],
            "huella": partition["huella"],
            "origen": copy.path.name,
        }
    # Residual of E4c1-02: one hex digit changed in a fingerprint of the manifest, with the
    # rows and the dump kept, makes the copy no source of reuse: the hot copy takes that
    # fingerprint in its own snapshot and never propagates the altered value.
    slots = "market.depth_slot_status_p20150314"
    true_print = hot.manifest["tablas"][slots]["huella"]
    text = (copy.path / local.MANIFEST).read_text(encoding="utf-8")
    flipped = "0" if true_print[-1] != "0" else "1"
    (copy.path / local.MANIFEST).write_text(
        text.replace(true_print, true_print[:-1] + flipped), encoding="utf-8", newline="\n"
    )
    assert local.published(directory, local.DAY_PREFIX) == []
    second = local.hot_copy(directory, recipients, now=NOW.replace(hour=11), dsn=dsn)
    assert second.manifest["tablas"][slots] == {
        "modo": "incluido",
        "filas": 3,
        "huella": true_print,
        "origen": "instantanea",
    }
    # The next run removes the copy, makes it again, and its fingerprints are reused again.
    assert copy.path in local.reconcile(directory)
    assert SEALED_DAY in local.pending_sealed_days(directory, set(), dsn)
    local.sealed_day_copy(directory, recipients, SEALED_DAY, now=NOW.replace(hour=12), dsn=dsn)
    third = local.hot_copy(directory, recipients, now=NOW.replace(hour=12), dsn=dsn)
    assert third.manifest["tablas"][slots]["origen"] == copy.path.name
    assert third.manifest["tablas"][slots]["huella"] == true_print
    # A sealed partition that loses a row (a broken seal) no longer matches its copy: the
    # hot copy stops and publishes nothing.
    with connect("postgres") as admin:
        admin.execute(
            "DELETE FROM market.depth_slot_status_p20150314 WHERE slot_start = %s",
            (datetime(2015, 3, 14, 0, 0, 20, tzinfo=UTC),),
        )
    later = NOW.replace(hour=13)
    with pytest.raises(local.BackupError, match="is sealed but has 2 rows, its copy 3"):
        local.hot_copy(directory, recipients, now=later, dsn=dsn)
    assert not (directory / f"caliente-{later:%Y%m%dT%H%M%SZ}").exists()


def test_a_json_with_decimals_has_its_fingerprint(connect: Connect) -> None:
    """§7.5.17: the levels of a signal are floats. Their last digit counts, and so does an exact
    decimal beyond the 18 of the accounting; how many zeros it ends with does not."""
    schema = "kbot_backup_decimales"

    def fingerprint(text: str) -> str:
        with connect("postgres", autocommit=False) as conn:
            conn.execute(f"CREATE SCHEMA {schema}")
            conn.execute(f"CREATE TABLE {schema}.t (id int PRIMARY KEY, v jsonb)")
            conn.execute(f"INSERT INTO {schema}.t VALUES (1, %s::jsonb), (2, NULL)", (text,))
            found = local._relation_fingerprint(conn, schema, "t")
            conn.rollback()
        assert found.rows == 2
        return found.hexdigest()

    whole = fingerprint('{"nivel": 0.0030000000000000005, "otros": [1.10, 100.0, 7]}')
    assert fingerprint('{"otros": [1.1, 100.00, 7], "nivel": 0.00300000000000000050}') == whole
    assert fingerprint('{"nivel": 0.0030000000000000004, "otros": [1.10, 100.0, 7]}') != whole
    assert fingerprint('{"nivel": 0.0030000000000000005, "otros": [1.10, 100.1, 7]}') != whole
    # a number is not the string that says it, at any depth (F5E5B-04)
    assert fingerprint('{"nivel": "0.0030000000000000005", "otros": [1.10, 100.0, 7]}') != whole
    assert fingerprint('{"nivel": 0.0030000000000000005, "otros": ["1.1", 100.0, 7]}') != whole
    assert fingerprint('{"nivel": 0.0030000000000000005, "otros": [1.10, 100.0, "7"]}') != whole
    # an integer that Python does not take as one, alone or inside
    long = "1" + "0" * 4999
    for form in ("%s", '{"a": [%s]}'):
        assert fingerprint(form % long) == fingerprint(form % f"{long}.0")
        assert fingerprint(form % long) != fingerprint(form % f'"{long}"')
        assert fingerprint(form % long) != fingerprint(form % (long[:-1] + "1"))


def test_a_tier_without_ceiling_has_its_fingerprint(connect: Connect) -> None:
    """F5K1-13: the first copy of Kraken's base stopped here. It is read back from PostgreSQL as
    ``Infinity``, and it is not the highest number that would do in its place."""

    def fingerprint(ceiling: str) -> str:
        with connect("postgres", autocommit=False) as conn:
            conn.execute(
                "INSERT INTO market.risk_tiers (market, symbol, observed_at, level,"
                " min_risk_limit, max_risk_limit, max_leverage, initial_margin, maintain_margin)"
                " VALUES ('FUTURES', 'PFSINTECHOUSD', '2015-01-01T00:00Z', 1, 0, %s::numeric,"
                " 10, 0.1, 0.05)",
                (ceiling,),
            )
            found = local._relation_fingerprint(conn, "market", "risk_tiers")
            conn.rollback()
        return found.hexdigest()

    assert fingerprint("Infinity") != fingerprint("1000000000000")
    with pytest.raises(ValueError, match="not a finite number"):
        fingerprint("NaN")


def test_fingerprints_see_a_changed_value_and_a_moved_partition_bound(
    connect: Connect,
) -> None:
    """E4c1-02: a value changed with the same count changes the fingerprint of its table.
    E4c1-03: the bounds of a partition are in the fingerprint of the catalog, and putting
    them back gives the same fingerprint again."""
    schema = "kbot_backup_prueba"

    def fingerprints() -> tuple[str, tuple[int, str]]:
        with connect("kbot_backup", autocommit=False) as backup, backup.transaction():
            table = local._relation_fingerprint(backup, schema, "t")
            return local.catalog_fingerprint(backup), (table.rows, table.hexdigest())

    def bound(upper: str) -> None:
        admin.execute(f"ALTER TABLE {schema}.p DETACH PARTITION {schema}.p_1")
        admin.execute(
            f"ALTER TABLE {schema}.p ATTACH PARTITION {schema}.p_1"
            f" FOR VALUES FROM ('2020-01-01') TO ('{upper}')"
        )

    with connect("postgres") as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            admin.execute(f"CREATE TABLE {schema}.t (id int PRIMARY KEY, v text)")
            admin.execute(f"INSERT INTO {schema}.t VALUES (1, 'a'), (2, 'b')")
            admin.execute(f"CREATE TABLE {schema}.p (d date NOT NULL) PARTITION BY RANGE (d)")
            admin.execute(
                f"CREATE TABLE {schema}.p_1 PARTITION OF {schema}.p"
                " FOR VALUES FROM ('2020-01-01') TO ('2020-01-02')"
            )
            catalog, table = fingerprints()
            admin.execute(f"UPDATE {schema}.t SET v = 'c' WHERE id = 2")
            catalog_after, table_after = fingerprints()
            assert table_after[0] == table[0] and table_after[1] != table[1]
            assert catalog_after == catalog  # a value is not the catalog
            bound("2020-01-03")
            assert fingerprints()[0] != catalog
            bound("2020-01-02")
            assert fingerprints()[0] == catalog
        finally:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


def test_the_hot_copy_leaves_out_the_data_of_a_day_and_the_previa_never_does(
    connect: Connect,
    partitions: Partitions,
    dsn: str,
    identities: tuple[list[Path], Path],
    tmp_path: Path,
) -> None:
    """E4c-2 (02 §13.1, point 4, E4c-2, point 4): a day whose copy is verified in the
    bucket stays out of the hot copy by partition (``--exclude-table-data``), with its
    tables kept empty for the restore; the manifest marks its partitions ``excluido``, with
    the rows and fingerprints of the day copy, and fixes the identity of that copy and the
    generation of the day. The copy taken before an update leaves out nothing."""
    keys, recipients = identities
    directory = tmp_path / "copias"
    directory.mkdir()
    day = date(2015, 3, 21)
    sealed_day(connect, partitions, day)
    day_copy = local.sealed_day_copy(directory, recipients, day, now=NOW, dsn=dsn)
    root = tmp_path / "archivo"
    root.mkdir()
    archiver.archive_pending(lambda: connect("kbot_archive"), root)
    with connect("kbot_archive") as archive:
        row = archive.execute(
            "SELECT generation_id FROM market.archive_generations WHERE day = %s", (day,)
        ).fetchone()
    assert row is not None
    dependency = {
        "copia": day_copy.path.name,
        "objeto": f"dia/{day_copy.path.name}/volcado.age",
        "sha256": "1" * 64,
        "objeto_manifiesto": f"dia/{day_copy.path.name}/manifiesto.json",
        "sha256_manifiesto": "2" * 64,
        "verificada": NOW.isoformat(),
    }
    hot = local.hot_copy(
        directory, recipients, now=NOW, dsn=dsn, omit={day: dependency}, listing="L1"
    )
    manifest = hot.manifest
    assert manifest["listado"] == "L1"
    assert manifest["dias_excluidos"] == [
        {"dia": day.isoformat(), "copia_de_dia": dependency, "generacion": str(row[0])}
    ]
    assert set(manifest["archivo"]) == {"dias_elegibles", "generaciones_vigentes"}
    for partition in day_copy.manifest["particiones"]:
        assert manifest["tablas"][partition["particion"]] == {
            "modo": "excluido",
            "filas": partition["filas"],
            "huella": partition["huella"],
            "origen": day_copy.path.name,
        }
    compact = f"{day:%Y%m%d}"
    listing = restore_listing(decrypt(keys[0], hot.path / local.DUMP, tmp_path / "hot.dump"))
    for name in archiver.TABLES:
        assert f"TABLE market {name}_p{compact} " in listing, name  # restored empty, sealed
        assert f"TABLE DATA market {name}_p{compact} " not in listing, name
    previa = local.previa_copy(directory, recipients, now=NOW.replace(hour=11), dsn=dsn)
    assert previa.path.name == "previa-20261117T114000Z"
    assert previa.manifest["clase"] == "previa" and previa.manifest["dias_excluidos"] == []
    assert previa.manifest["listado"] is None
    listing = restore_listing(decrypt(keys[1], previa.path / local.DUMP, tmp_path / "pre.dump"))
    for name in archiver.TABLES:
        assert f"TABLE DATA market {name}_p{compact} " in listing, name
    # A day that is not sealed cannot be left out.
    with pytest.raises(local.BackupError, match="not sealed"):
        local.hot_copy(
            directory,
            recipients,
            now=NOW.replace(hour=12),
            dsn=dsn,
            omit={date(2015, 3, 22): dependency},
        )


def test_a_copy_that_fails_leaves_nothing_on_the_disk(dsn: str, tmp_path: Path) -> None:
    """age rejects the recipients after pg_dump wrote the plain dump: the attempt goes."""
    broken = tmp_path / "recipients.txt"
    broken.write_text("age1notakey\nage1notakeyeither\n", encoding="utf-8")
    directory = tmp_path / "copias"
    directory.mkdir()
    with pytest.raises(local.BackupError, match="age failed"):
        local.hot_copy(directory, broken, now=NOW, dsn=dsn)
    assert list(directory.iterdir()) == []


def test_the_global_objects_decrypt_to_the_roles_of_the_cluster(
    pghost: str,
    identities: tuple[list[Path], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys, recipients = identities
    monkeypatch.setenv("PGUSER", "postgres")  # on the server the service runs as postgres
    directory = tmp_path / "globales"
    directory.mkdir()
    copy = local.globals_copy(
        directory, recipients, now=NOW, dsn=f"host={pghost} dbname=kbot user=postgres"
    )
    plain = decrypt(keys[1], copy.path / local.DUMP, tmp_path / "globals.sql")
    assert local.sha256_file(plain) == copy.manifest["volcado"]["sha256_claro"]
    text = plain.read_text(encoding="utf-8")
    assert "CREATE ROLE kbot_backup" in text and "CREATE ROLE kbot_ingest" in text
    assert not list(directory.rglob("volcado.sql"))


def eligible(connect: Connect, day: date) -> str:
    """The archived generation of ``day``, verificado_fuera, with its external copy current
    and made eligible (02 §13.1, point 4, «E4c-4b», points 2 and 3)."""
    with connect("kbot_archive") as archive:
        row = archive.execute(
            "SELECT generation_id FROM market.archive_generations WHERE day = %s", (day,)
        ).fetchone()
        assert row is not None
        generation = str(row[0])
        archive.execute(
            "INSERT INTO market.archive_generation_states (generation_id, state)"
            " VALUES (%s, 'verificado_fuera') ON CONFLICT DO NOTHING",
            (generation,),
        )
        archive.execute(
            "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
            " VALUES (%s, true, 1)",
            (generation,),
        )
        made = archive.execute(
            "SELECT market.make_eligible(%s, %s, %s)", (generation, f"r-{day}", "a" * 64)
        ).fetchone()
        assert made == (1,)
    return generation


def test_the_class_two_leaves_out_an_eligible_day_and_a_retired_day_goes_apart(
    connect: Connect,
    partitions: Partitions,
    dsn: str,
    identities: tuple[list[Path], Path],
    tmp_path: Path,
) -> None:
    """«E4c-4b», point 5. A day with a generation eligible and with its external copy
    current is left out of the hot copy and of the one before an update, with no day copy:
    the manifest fixes that generation and takes the rows and fingerprints of its files. A
    retired day goes apart, in ``dias_retirados``. A day whose day copy has an intention of
    deletion in the bucket is not left out by class 1. Each copy carries its number, and
    ends publicada in market.backup_runs."""
    keys, recipients = identities
    directory = tmp_path / "copias"
    directory.mkdir()
    second, retired, intended = date(2015, 4, 21), date(2015, 4, 22), date(2015, 4, 23)
    for day in (second, retired, intended):
        sealed_day(connect, partitions, day)
    root = tmp_path / "archivo"
    root.mkdir()
    archiver.archive_pending(lambda: connect("kbot_archive"), root)
    generation = eligible(connect, second)
    gone = eligible(connect, retired)
    with connect("kbot_retire") as retirer:
        assert retirer.execute("SELECT market.retire_day(%s, %s)", (retired, gone)).fetchone() == (
            12,
        )
    day_copy = local.sealed_day_copy(directory, recipients, intended, now=NOW, dsn=dsn)
    dependency = {
        "copia": day_copy.path.name,
        "objeto": f"dia/{day_copy.path.name}/volcado.age",
        "sha256": "1" * 64,
        "objeto_manifiesto": f"dia/{day_copy.path.name}/manifiesto.json",
        "sha256_manifiesto": "2" * 64,
        "verificada": NOW.isoformat(),
    }
    with connect("postgres") as admin:  # an intention, as the protocol of point 7 leaves it
        admin.execute(
            "INSERT INTO market.day_copy_deletions (destination, day, objects, identities,"
            " generations, last_run) VALUES ('cubo', %s, %s, %s, '[]', 0)",
            (
                intended,
                json.dumps([dependency["objeto"], dependency["objeto_manifiesto"]]),
                json.dumps(["e1", "e2"]),
            ),
        )

    hot = local.hot_copy(
        directory,
        recipients,
        now=NOW.replace(hour=13),
        dsn=dsn,
        omit={intended: dependency, retired: dependency},
        listing="L2",
    )
    manifest = hot.manifest
    excluded = {e["dia"]: e for e in manifest["dias_excluidos"]}
    assert excluded[second.isoformat()] == {
        "dia": second.isoformat(),
        "copia_de_dia": None,
        "generacion": generation,
    }
    assert intended.isoformat() not in excluded  # its day copy is condemned: carried whole
    assert retired.isoformat() not in excluded
    assert {"dia": retired.isoformat(), "generacion": gone} in manifest["dias_retirados"]
    assert isinstance(manifest["numero_copia"], int)
    with connect("kbot_archive") as archive:
        files = {
            f"market.{table}_p{second:%Y%m%d}": (int(rows), str(fingerprint))
            for table, rows, fingerprint in archive.execute(
                "SELECT table_name, row_count, fingerprint FROM market.archive_files"
                " WHERE generation_id = %s",
                (generation,),
            )
        }
    assert len(files) == len(archiver.TABLES)
    for partition, (rows, fingerprint) in files.items():
        assert manifest["tablas"][partition] == {
            "modo": "excluido",
            "filas": rows,
            "huella": fingerprint,
            "origen": f"generacion-{generation}",
        }
    assert not any(f"_p{retired:%Y%m%d}" in name for name in manifest["tablas"])
    listing = restore_listing(decrypt(keys[0], hot.path / local.DUMP, tmp_path / "hot2.dump"))
    for name in archiver.TABLES:
        assert f"TABLE DATA market {name}_p{second:%Y%m%d} " not in listing, name
        assert f"TABLE DATA market {name}_p{intended:%Y%m%d} " in listing, name
    previa = local.previa_copy(directory, recipients, now=NOW.replace(hour=14), dsn=dsn)
    assert {e["dia"] for e in previa.manifest["dias_excluidos"]} >= {second.isoformat()}
    assert all(e["copia_de_dia"] is None for e in previa.manifest["dias_excluidos"])
    assert previa.manifest["numero_copia"] > manifest["numero_copia"]
    with connect("postgres") as admin:
        ends = dict(
            admin.execute(
                "SELECT run, state FROM market.backup_run_ends WHERE run = ANY(%s)",
                ([manifest["numero_copia"], previa.manifest["numero_copia"]],),
            ).fetchall()
        )
    assert ends == {
        manifest["numero_copia"]: "publicada",
        previa.manifest["numero_copia"]: "publicada",
    }
