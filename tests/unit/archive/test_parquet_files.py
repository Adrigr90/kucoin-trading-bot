"""Parquet files of the archive: exact types, zstd, read back (02 §3.9)."""

from __future__ import annotations

import errno
import os
import re
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from kbot.archive import parquet
from kbot.archive.parquet import Column

COLUMNS = (
    Column("market", "text"),
    Column("depth", "smallint"),
    Column("sequence", "bigint"),
    Column("price", "numeric"),
    Column("at", "timestamp with time zone"),
    Column("ok", "boolean"),
    Column("levels", "jsonb"),
    Column("day", "date"),
    Column("count", "integer"),
)
AT = datetime(2026, 11, 10, 12, 0, 0, 500000, tzinfo=UTC)
ROWS = [
    ("SPOT", 5, 1, Decimal("100.5"), AT, True, '[["100.5","2"]]', date(2026, 11, 10), 3),
    ("SPOT", 50, 2, Decimal("-0.000000000000000001"), AT, False, None, date(2026, 11, 10), 0),
    ("FUTURES", 5, 3, Decimal(0), AT, None, "[]", None, None),
    ("FUTURES", 5, 4, None, AT, True, "[]", date(2026, 11, 10), -7),
]


def test_a_file_read_back_holds_exactly_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "t.parquet"
    written = parquet.write(path, COLUMNS, [ROWS[:2], ROWS[2:]], {"kbot.table": "t"})
    read = parquet.read_fingerprint(path, COLUMNS)
    assert (read.rows, read.hexdigest()) == (4, written.hexdigest())
    assert len(parquet.sha256(path)) == 64
    file = pq.ParquetFile(path)
    assert file.schema_arrow.metadata[b"kbot.table"] == b"t"
    assert file.metadata.row_group(0).column(0).compression == "ZSTD"
    assert file.schema_arrow.field("price").type == pa.decimal128(38, 24)
    assert file.schema_arrow.metadata.get(b"kbot.format") is None, "the archiver adds it"


def test_an_empty_day_is_a_file_with_its_columns_and_no_row(tmp_path: Path) -> None:
    path = tmp_path / "e.parquet"
    written = parquet.write(path, COLUMNS, [], {})
    read = parquet.read_fingerprint(path, COLUMNS)
    assert (read.rows, read.hexdigest()) == (0, written.hexdigest())
    assert pq.ParquetFile(path).schema_arrow.names == [c.name for c in COLUMNS]


@pytest.mark.parametrize(
    "value",
    ["1." + "0" * 24 + "1", "-0." + "0" * 24 + "1", "1" + "0" * 14, "-1" + "0" * 14],
    ids=["25 decimals", "25 decimals, negative", "15 integer digits", "15, negative"],
)
def test_a_number_that_does_not_fit_is_refused_never_rounded(tmp_path: Path, value: str) -> None:
    """Beyond 24 decimals or 14 integer digits the write fails before any reader can
    compute with the value: nothing is rounded and nothing is written."""
    path = tmp_path / "x.parquet"
    with pytest.raises(pa.ArrowInvalid):
        parquet.write(path, (Column("price", "numeric"),), [[(Decimal(value),)]], {})


# What KuCoin sends that decimal128(38, 18) refused, and the limits of the format.
REAL_AND_LIMITS = [
    "7685.59829732743707761776",  # NEAR-USDT turnover, 17 Nov 12:25: 20 decimals
    "31221.04204122215401008424",  # ZEC-USDT turnover, 17 Nov 18:01: 20 decimals
    "33.65669128230540883166",  # its volume: 20 decimals
    "7685.598297327437077617761",  # 21 decimals, as the WebSocket turnovers
    "99999999999.12345678901234567890",  # 11 integer digits and 20 decimals
    "1.000000000000000000000001",  # DuckDB read it as 1.0 from decimal256 (DC-01)
    "0." + "0" * 23 + "1",  # 24 decimals, the most
    "9" * 14 + "." + "9" * 24,  # 14 integer digits and 24 decimals, the largest
    "-" + "9" * 14 + "." + "9" * 24,
]


@pytest.mark.parametrize("value", REAL_AND_LIMITS)
def test_the_real_decimals_of_kucoin_fit_exactly(tmp_path: Path, value: str) -> None:
    """Format 2 (18 Nov 2026): the Spot volumes and turnovers KuCoin sends, with up to 21
    decimals, that decimal128(38, 18) refused and would have stopped the archive of the
    17th. They are read back exactly, with the same fingerprint."""
    path = tmp_path / "x.parquet"
    columns = (Column("turnover", "numeric"),)
    written = parquet.write(path, columns, [[(Decimal(value),)]], {})
    read = parquet.read_fingerprint(path, columns)
    assert (read.rows, read.hexdigest()) == (1, written.hexdigest())
    assert pq.read_table(path).column(0).to_pylist() == [Decimal(value)]


def test_duckdb_reads_the_decimals_exactly(tmp_path: Path) -> None:
    """Review DC-01: DuckDB, the reader of the archive, must see a decimal and the exact
    values. A precision over 38 (decimal256) it reads as a DOUBLE, without an error, and
    7685.59829732743707761776 comes back as 7685.598297327437."""
    path = tmp_path / "x.parquet"
    columns = (Column("turnover", "numeric"),)
    parquet.write(path, columns, [[(Decimal(v),) for v in REAL_AND_LIMITS]], {})
    query = "SELECT turnover, typeof(turnover) FROM read_parquet(?)"
    with duckdb.connect() as conn:
        parquet.check_duckdb(conn, [path])
        rows = conn.sql(query, params=[str(path)]).fetchall()
    assert [kind for _, kind in rows] == ["DECIMAL(38,24)"] * len(REAL_AND_LIMITS)
    assert [value for value, _ in rows] == [Decimal(v) for v in REAL_AND_LIMITS]


@pytest.mark.parametrize("nested", [False, True], ids=["column", "in a list of structs"])
def test_a_reading_that_would_lose_digits_is_refused_before_computing(
    tmp_path: Path, nested: bool
) -> None:
    """Review DC-01: a decimal wider than 38 digits reaches DuckDB as a DOUBLE, also inside a
    list of structs (as the typed books of the measurement), and 1.000000000000000000000001
    would be 1.0. The check refuses the file before any query; the decimals of formats 1
    and 2, each in its own reading, pass it."""
    value = Decimal("7685.598297327437077617")  # fits in format 1 too

    def file(name: str, kind: pa.DataType) -> Path:
        level = pa.list_(pa.struct([("price", kind)]))
        column = pa.array([[{"price": value}]], level) if nested else pa.array([value], kind)
        path = tmp_path / f"{name}.parquet"
        pq.write_table(pa.table({"turnover": column}), path)
        return path

    formats = [file("format_1", pa.decimal128(38, 18)), file("format_2", pa.decimal128(38, 24))]
    wide = file("wide", pa.decimal256(76, 24))
    place = "turnover[].price" if nested else "turnover"
    with duckdb.connect() as conn:
        for path in formats:
            parquet.check_duckdb(conn, [path])
        with pytest.raises(
            ValueError, match=rf"wide\.parquet: {re.escape(place)} is decimal256.*double"
        ):
            parquet.check_duckdb(conn, [wide])


DC_01 = ["7685.59829732743707761776", "1.000000000000000000000001"]


@pytest.mark.parametrize("empty_first", [True, False], ids=["empty file first", "empty last"])
def test_files_are_checked_as_the_query_reads_them_together(
    tmp_path: Path, empty_first: bool
) -> None:
    """Review DC-02: DuckDB reads several files with the types of the first one. After an
    empty file of format 1, the values of DC-01 in a file of format 2 would come back with
    18 decimals (1.000000000000000000000001 as 1.000000000000000000). The check reads the
    files as the query does, together and in its order: an empty file of format 1 and one of
    format 2 are refused in either order, before computing, and the file whose type would
    change is named; an empty file of format 2 and the full one are read exactly."""
    numeric = (Column("turnover", "numeric"),)
    full, empty_2 = tmp_path / "format_2.parquet", tmp_path / "empty_2.parquet"
    parquet.write(full, numeric, [[(Decimal(v),) for v in DC_01]], {})
    parquet.write(empty_2, numeric, [], {})
    empty_1 = tmp_path / "empty_1.parquet"
    pq.write_table(pa.table({"turnover": pa.array([], pa.decimal128(38, 18))}), empty_1)

    def together(empty: Path) -> list[str]:
        return [str(path) for path in ([empty, full] if empty_first else [full, empty])]

    changed, held, read = ("format_2", 24, 18) if empty_first else ("empty_1", 18, 24)
    refused = (
        rf"{changed}\.parquet: turnover is decimal128\(38, {held}\) in the file"
        rf" and decimal128\(38, {read}\) in DuckDB"
    )
    query = "SELECT turnover, typeof(turnover) FROM read_parquet(?)"
    with duckdb.connect() as conn:
        with pytest.raises(ValueError, match=refused):
            parquet.check_duckdb(conn, together(empty_1))
        parquet.check_duckdb(conn, together(empty_2))
        rows = conn.sql(query, params=[together(empty_2)]).fetchall()
    assert rows == [(Decimal(v), "DECIMAL(38,24)") for v in DC_01]


@pytest.mark.parametrize(
    "later", [pa.array(["1.0000000000000000000000009"]), pa.array([0.1])], ids=["text", "double"]
)
def test_nothing_read_after_a_decimal_may_become_one(tmp_path: Path, later: pa.Array) -> None:
    """Found while fixing DC-02: in a file read after one with a decimal, DuckDB casts the
    text or the DOUBLE of the same column to that decimal without an error, and rounds it
    (the text comes back as 1.000000000000000000000001). The check refuses it."""
    first, other = tmp_path / "first.parquet", tmp_path / "later.parquet"
    parquet.write(first, (Column("turnover", "numeric"),), [[(Decimal(DC_01[0]),)]], {})
    pq.write_table(pa.table({"turnover": later}), other)
    refused = rf"later\.parquet: turnover is {later.type} in the file and decimal128\(38, 24\)"
    with duckdb.connect() as conn, pytest.raises(ValueError, match=refused):
        parquet.check_duckdb(conn, [first, other])


def test_a_file_with_other_columns_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "t.parquet"
    parquet.write(path, COLUMNS, [ROWS], {})
    with pytest.raises(ValueError, match="columns"):
        parquet.read_fingerprint(path, COLUMNS[:-1])


def test_a_type_without_a_parquet_form_is_refused() -> None:
    with pytest.raises(TypeError):
        _ = Column("x", "uuid").arrow_type


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot open a directory to sync it")
def test_an_error_syncing_a_directory_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E3b-02: on the server, an I/O error syncing a directory stops the archive."""

    def eio(descriptor: int) -> None:
        raise OSError(errno.EIO, "input/output error")

    monkeypatch.setattr(parquet.os, "fsync", eio)
    with pytest.raises(OSError):
        parquet.sync(tmp_path)


# Format 3 (E4C3-33): a numeric of the archive is its exact text, with its scale.
TEXT_COLUMNS = (Column("turnover", "numeric", numeric_text=True),)
FORMAT_3 = [
    "11659.43858243174537602913322507056",  # WebSocket turnover, 20 Nov: 29 decimals
    "92699.9294950197216249049926048",  # 21 Nov: 25 decimals
    "18375.1984910156728653767727423262",  # 23 Nov: 28 decimals
    "4990.82696110346006505881859002544",  # 24 Nov: 29 decimals
    "2492.42175806076523102980121006564",  # 2 Dec: 29 decimals
    "0.1234567890123456789012345678901234",  # 34 significant digits
    "123456789012.12345678901234567890",  # 12 integer digits and 20 decimals
    "1" + "0" * 29 + ".5",  # 30 integer digits
    "0." + "0" * 39 + "1",  # 40 decimals
    "-7685.59829732743707761776",
    "0",
    "0.00000000",  # a zero with its scale
    "1.50",  # trailing zeros: the scale of PostgreSQL is kept
    "-0.000000010",
]


def test_format_3_keeps_every_numeric_exactly_with_its_scale(tmp_path: Path) -> None:
    """Format 3: what decimal128(38, 24) refused, and much more, is written as the exact text
    PostgreSQL holds, read back as the same Decimal and with the fingerprint of the rows.
    ``NULL`` stays ``NULL``."""
    path = tmp_path / "x.parquet"
    rows = [(Decimal(v),) for v in FORMAT_3] + [(None,)]
    written = parquet.write(path, TEXT_COLUMNS, [rows], {})
    read = parquet.read_fingerprint(path, TEXT_COLUMNS)
    assert (read.rows, read.hexdigest()) == (len(rows), written.hexdigest())
    assert pq.ParquetFile(path).schema_arrow.field("turnover").type == pa.string()
    assert pq.read_table(path).column(0).to_pylist() == [*FORMAT_3, None]


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "sNaN"])
def test_format_3_refuses_what_is_not_a_finite_decimal(tmp_path: Path, value: str) -> None:
    path = tmp_path / "x.parquet"
    with pytest.raises(ValueError, match="not a finite number"):
        parquet.write(path, TEXT_COLUMNS, [[(Decimal(value),)]], {})


@pytest.mark.parametrize("text", ["1e5", "1E-7", " 1", "1 ", "+1", "1.", ".5", "1,5", "abc", ""])
def test_a_text_that_is_not_an_exact_decimal_fails_the_reading(tmp_path: Path, text: str) -> None:
    """Read back, a numeric of format 3 must be a finite decimal without exponent: anything
    else fails the verification of the file instead of becoming another number."""
    path = tmp_path / "x.parquet"
    pq.write_table(pa.table({"turnover": pa.array([text], pa.string())}), path)
    with pytest.raises(ValueError, match="not an exact decimal of the archive"):
        parquet.read_fingerprint(path, TEXT_COLUMNS)


def test_a_file_of_format_2_still_reads_back_as_its_decimals(tmp_path: Path) -> None:
    """The generations of formats 1 and 2 are never rewritten: read with the columns of
    format 3, a decimal of the file is taken as it is, with the same fingerprint."""
    path = tmp_path / "x.parquet"
    written = parquet.write(path, (Column("turnover", "numeric"),), [[(Decimal("1.5"),)]], {})
    read = parquet.read_fingerprint(path, TEXT_COLUMNS)
    assert (read.rows, read.hexdigest()) == (1, written.hexdigest())


def test_duckdb_reads_format_3_as_its_exact_text(tmp_path: Path) -> None:
    path = tmp_path / "x.parquet"
    parquet.write(path, TEXT_COLUMNS, [[(Decimal(v),) for v in FORMAT_3]], {})
    with duckdb.connect() as conn:
        parquet.check_duckdb(conn, [path])
        rows = conn.sql(
            "SELECT turnover, typeof(turnover) FROM read_parquet(?)", params=[str(path)]
        ).fetchall()
    assert rows == [(v, "VARCHAR") for v in FORMAT_3]


def test_the_checked_conversion_returns_exact_decimals_when_every_value_fits(
    tmp_path: Path,
) -> None:
    """The real turnovers have up to 29 decimals and 5 integer digits: DECIMAL(38, 30) holds
    them, and the query gets every digit."""
    path = tmp_path / "x.parquet"
    real = FORMAT_3[:5]
    parquet.write(path, TEXT_COLUMNS, [[(Decimal(v),) for v in real]], {})
    with duckdb.connect() as conn:
        parquet.check_duckdb(conn, [path])
        expression = parquet.checked_decimal(conn, [path], "turnover", 38, 30)
        rows = conn.sql(f"SELECT {expression} FROM read_parquet(?)", params=[str(path)]).fetchall()
    assert expression == 'CAST("turnover" AS DECIMAL(38, 30))'
    assert [r[0] for r in rows] == [Decimal(v) for v in real]


@pytest.mark.parametrize(
    ("value", "scale"),
    [
        (FORMAT_3[0], 24),  # 29 decimals in DECIMAL(38, 24): the cast would round it
        ("1" + "0" * 14, 24),  # 15 integer digits in DECIMAL(38, 24)
        ("123456789.5", 30),  # 9 integer digits in DECIMAL(38, 30)
    ],
    ids=["too many decimals", "too many integer digits", "too many for the scale asked"],
)
def test_the_checked_conversion_refuses_before_computing(
    tmp_path: Path, value: str, scale: int
) -> None:
    """Review DC-01 for format 3: DuckDB rounds a text when it casts it to a decimal without
    room for its digits, without an error. The conversion fails before any query."""
    path = tmp_path / "x.parquet"
    parquet.write(path, TEXT_COLUMNS, [[(Decimal("1.5"),), (Decimal(value),)]], {})
    with duckdb.connect() as conn, pytest.raises(ValueError, match="1 values do not fit"):
        parquet.checked_decimal(conn, [path], "turnover", 38, scale)


def test_the_checked_conversion_is_only_for_the_text_of_format_3(tmp_path: Path) -> None:
    path = tmp_path / "x.parquet"
    parquet.write(path, (Column("turnover", "numeric"),), [[(Decimal("1.5"),)]], {})
    with duckdb.connect() as conn, pytest.raises(ValueError, match="not the text of format 3"):
        parquet.checked_decimal(conn, [path], "turnover")
    for precision, scale in ((0, 0), (39, 10), (3, 4), (10, -1)):
        with duckdb.connect() as conn, pytest.raises(ValueError, match="no DECIMAL"):
            parquet.checked_decimal(conn, [path], "turnover", precision, scale)


def converted(path: Path, column: str, precision: int, scale: int) -> list[object]:
    with duckdb.connect() as conn:
        parquet.check_duckdb(conn, [path])
        expression = parquet.checked_decimal(conn, [path], column, precision, scale)
        rows = conn.sql(f"SELECT {expression} FROM read_parquet(?)", params=[str(path)]).fetchall()
    return [row[0] for row in rows]


@pytest.mark.parametrize(
    ("precision", "values"),
    [
        (3, ["0.125", "-0.125", "0", "0.5", None]),
        (38, ["0." + "1234567890" * 3 + "1234567", "-0." + "0" * 37 + "1", "0", None]),
    ],
    ids=["DECIMAL(3, 3)", "DECIMAL(38, 38)"],
)
def test_a_scale_equal_to_the_precision_takes_the_fractions_that_fit(
    tmp_path: Path, precision: int, values: list[str | None]
) -> None:
    """DC-07: with no room for integer digits, only a 0 may stand before the point, and the
    fractions, the negatives, the zero and NULL come back exact."""
    path = tmp_path / "x.parquet"
    rows = [(None if v is None else Decimal(v),) for v in values]
    parquet.write(path, TEXT_COLUMNS, [rows], {})
    assert converted(path, "turnover", precision, precision) == [
        None if v is None else Decimal(v) for v in values
    ]


@pytest.mark.parametrize(
    ("value", "precision", "scale"),
    [("1", 3, 3), ("-1.5", 3, 3), ("0.1234", 3, 3), ("1.0", 38, 38), ("1.5", 10, 0)],
    ids=["1 in (3, 3)", "-1.5 in (3, 3)", "4 decimals in (3, 3)", "1.0 in (38, 38)", "scale 0"],
)
def test_what_does_not_fit_a_small_type_is_refused(
    tmp_path: Path, value: str, precision: int, scale: int
) -> None:
    path = tmp_path / "x.parquet"
    parquet.write(path, TEXT_COLUMNS, [[(Decimal("0"),), (Decimal(value),)]], {})
    with duckdb.connect() as conn, pytest.raises(ValueError, match="1 values do not fit"):
        parquet.checked_decimal(conn, [path], "turnover", precision, scale)


def test_scale_zero_takes_the_integers_that_fit(tmp_path: Path) -> None:
    path = tmp_path / "x.parquet"
    values = ["123", "-45", "0", "9999999999"]
    parquet.write(path, TEXT_COLUMNS, [[(Decimal(v),) for v in values]], {})
    assert converted(path, "turnover", 10, 0) == [Decimal(v) for v in values]


@pytest.mark.parametrize("text_first", [False, True], ids=["format 2 first", "format 3 first"])
def test_formats_2_and_3_are_never_read_together(tmp_path: Path, text_first: bool) -> None:
    """DC-02 for format 3: DuckDB reads a list of files with the types of the first one, so a
    decimal of format 2 and a text of format 3 in one reading change each other's type.
    ``check_duckdb`` refuses the list in either order, before computing."""
    two, three = tmp_path / "two.parquet", tmp_path / "three.parquet"
    parquet.write(two, (Column("turnover", "numeric"),), [[(Decimal("1.5"),)]], {})
    parquet.write(three, TEXT_COLUMNS, [[(Decimal(FORMAT_3[0]),)]], {})
    together = [three, two] if text_first else [two, three]
    with duckdb.connect() as conn, pytest.raises(ValueError, match="would not be read exactly"):
        parquet.check_duckdb(conn, together)


def test_the_history_of_the_pc_keeps_decimal128() -> None:
    """``kbot.history`` (F3-E1) writes its own format with the decimals of format 2: only a
    column with ``numeric_text`` is a text."""
    assert Column("turnover", "numeric").arrow_type == pa.decimal128(38, 24)
    assert Column("turnover", "numeric", numeric_text=True).arrow_type == pa.string()
    assert Column("symbol", "text", numeric_text=True).arrow_type == pa.string()
    assert Column("rows", "bigint", numeric_text=True).arrow_type == pa.int64()


def test_the_text_of_format_3_does_not_depend_on_the_decimal_context(tmp_path: Path) -> None:
    """With a context of 3 digits, which would round any arithmetic, the text is still the
    value with all its digits and its scale: nothing is computed with it."""
    path = tmp_path / "x.parquet"
    with localcontext() as context:
        context.prec = 3
        parquet.write(path, TEXT_COLUMNS, [[(Decimal(v),) for v in FORMAT_3]], {})
        assert pq.read_table(path).column(0).to_pylist() == FORMAT_3
        assert [parquet.numeric_from_text(v) for v in FORMAT_3] == [Decimal(v) for v in FORMAT_3]


FORMAT_1 = pa.decimal128(38, 18)


def format_file(path: Path, kind: str, empty: bool) -> Path:
    """A file of one format, as the archive wrote it: format 1, 2 or 3."""
    values = [] if empty else ["1.5"]
    if kind == "1":
        pq.write_table(
            pa.table({"turnover": pa.array([Decimal(v) for v in values], FORMAT_1)}), path
        )
    elif kind == "2":
        parquet.write(path, (Column("turnover", "numeric"),), [[(Decimal(v),) for v in values]], {})
    else:
        parquet.write(path, TEXT_COLUMNS, [[(Decimal(v),) for v in values]], {})
    return path


@pytest.mark.parametrize(
    ("first", "second"),
    [("1", "3"), ("3", "1"), ("2", "3"), ("3", "2")],
    ids=["1 then 3", "3 then 1", "2 then 3", "3 then 2"],
)
@pytest.mark.parametrize("empty", ["first", "second", "neither"])
def test_files_of_different_formats_are_never_read_together(
    tmp_path: Path, first: str, second: str, empty: str
) -> None:
    """DC-02 for format 3: a mix of the formats 1, 2 and 3 is refused in either order, also
    when one of the files is empty, before anything is computed."""
    a = format_file(tmp_path / "a.parquet", first, empty == "first")
    b = format_file(tmp_path / "b.parquet", second, empty == "second")
    with duckdb.connect() as conn, pytest.raises(ValueError, match="would not be read exactly"):
        parquet.check_duckdb(conn, [a, b])


@pytest.mark.parametrize("empty", ["first", "second", "neither"])
def test_files_of_format_3_are_read_together(tmp_path: Path, empty: str) -> None:
    a = format_file(tmp_path / "a.parquet", "3", empty == "first")
    b = format_file(tmp_path / "b.parquet", "3", empty == "second")
    with duckdb.connect() as conn:
        parquet.check_duckdb(conn, [a, b])
