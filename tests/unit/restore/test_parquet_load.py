"""The archive read back for a restore (02 §13.1, point 4, E4c-4a, point 3, step 3): the rows
of formats 1, 2 and 3, exact, with the same fingerprint as the file."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from kbot.archive import parquet
from kbot.archive.archiver import Table
from kbot.archive.canonical import Fingerprint
from kbot.archive.parquet import Column
from kbot.restore import parquet_load

AT = datetime(2026, 11, 24, 10, 15, 0, 123456, tzinfo=UTC)
NAMES = ("market", "price", "turnover", "at", "levels", "day", "count", "ok")
TYPES = (
    "text",
    "numeric",
    "numeric",
    "timestamp with time zone",
    "jsonb",
    "date",
    "bigint",
    "boolean",
)
# The real values of format 3 (E4C3-33): 29 decimals and 34 significant digits, 30 integer
# digits, a scale to keep, a negative zero and a NULL.
TEXTS = [
    ("SPOT", "1.50", "71399.54766000000000000000000000000", '[["1.5","2"]]', 3, True),
    ("SPOT", "0.00000010", "123456789012345678901234567890.5", "[]", 0, False),
    ("FUTURES", "-0", "0.000000000000000000000000000001", None, -7, None),
    ("FUTURES", None, "12345.67891234567891234567891234", "{}", None, True),
]


def _table(numeric_text: bool) -> Table:
    columns = tuple(
        Column(n, t, numeric_text=numeric_text) for n, t in zip(NAMES, TYPES, strict=True)
    )
    return Table("candles", "open_time", columns, ("market", "at"))


def _rows(texts: list[tuple]) -> list[tuple]:
    return [
        (m, None if p is None else Decimal(p), Decimal(t), AT, levels, date(2026, 11, 24), c, ok)
        for m, p, t, levels, c, ok in texts
    ]


def _write(path: Path, table: Table, rows: list[tuple]) -> None:
    parquet.write(path, table.columns, [rows], {"kbot.format": "test"})


def _write_raw(path: Path, fields: list[pa.Field], data: list[list]) -> None:
    arrays = [pa.array(values, field.type) for values, field in zip(data, fields, strict=True)]
    pq.write_table(pa.Table.from_arrays(arrays, schema=pa.schema(fields)), path)


def _fingerprint(rows: list[tuple]) -> str:
    fingerprint = Fingerprint(NAMES)
    for row in rows:
        fingerprint.add(row)
    return fingerprint.hexdigest()


def test_format_3_comes_back_as_its_exact_text_with_its_scale(tmp_path: Path) -> None:
    path = tmp_path / "f3.parquet"
    table = _table(numeric_text=True)
    _write(path, table, _rows(TEXTS))
    back = list(parquet_load.rows(path, table))
    assert [None if r[1] is None else format(r[1], "f") for r in back] == [
        "1.50",
        "0.00000010",
        "-0",
        None,
    ]
    assert [format(r[2], "f") for r in back] == [t[2] for t in TEXTS]
    assert _fingerprint(back) == parquet.read_fingerprint(path, table.columns).hexdigest()


def test_format_2_comes_back_normalized_with_the_same_fingerprint(tmp_path: Path) -> None:
    path = tmp_path / "f2.parquet"
    table = _table(numeric_text=False)  # decimal128(38, 24), as format 2 wrote it
    rows = [
        ("SPOT", Decimal("1.50"), Decimal("7685.59829732743707761776"), AT, "[]", None, 1, True),
        ("SPOT", Decimal("-0.000000000000000000000001"), Decimal(0), AT, None, None, 2, None),
    ]
    _write(path, table, rows)
    assert pq.read_schema(path).field("price").type == pa.decimal128(38, 24)
    back = list(parquet_load.rows(path, table))
    assert [format(r[1], "f") for r in back] == ["1.5", "-0.000000000000000000000001"]
    assert [format(r[2], "f") for r in back] == ["7685.59829732743707761776", "0"]
    assert _fingerprint(back) == parquet.read_fingerprint(path, table.columns).hexdigest()


def test_format_1_comes_back_normalized(tmp_path: Path) -> None:
    path = tmp_path / "f1.parquet"
    table = _table(numeric_text=False)
    fields = [
        pa.field(c.name, pa.decimal128(38, 18) if c.sql_type == "numeric" else c.arrow_type)
        for c in table.columns
    ]
    data = [
        ["SPOT"],
        [Decimal("2.100000000000000000")],
        [Decimal("0.000000000000000001")],
        [AT],
        ["[]"],
        [date(2026, 10, 19)],
        [5],
        [False],
    ]
    _write_raw(path, fields, data)
    back = list(parquet_load.rows(path, table))
    assert format(back[0][1], "f") == "2.1"
    assert format(back[0][2], "f") == "0.000000000000000001"
    assert _fingerprint(back) == parquet.read_fingerprint(path, table.columns).hexdigest()


def test_other_columns_pass_through(tmp_path: Path) -> None:
    path = tmp_path / "f3.parquet"
    table = _table(numeric_text=True)
    _write(path, table, _rows(TEXTS))
    first = next(parquet_load.rows(path, table))
    assert first[0] == "SPOT"
    assert first[3] == AT
    assert first[4] == '[["1.5","2"]]'  # the JCS text, which PostgreSQL parses back
    assert first[5] == date(2026, 11, 24)
    assert first[6] == 3
    assert first[7] is True


@pytest.mark.parametrize("text", ["1e5", "NaN", "1.", ".5", "+1", " 1", "1,5", "Infinity"])
def test_a_text_that_is_not_an_exact_decimal_fails_the_loading(tmp_path: Path, text: str) -> None:
    path = tmp_path / "bad.parquet"
    table = _table(numeric_text=True)
    fields = [pa.field(c.name, c.arrow_type) for c in table.columns]
    data = [["SPOT"], [text], ["1"], [AT], ["[]"], [None], [1], [True]]
    _write_raw(path, fields, data)
    with pytest.raises(ValueError, match="not an exact decimal"):
        list(parquet_load.rows(path, table))


def test_a_numeric_stored_as_a_float_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "float.parquet"
    table = _table(numeric_text=True)
    fields = [
        pa.field(c.name, pa.float64() if c.name == "price" else c.arrow_type) for c in table.columns
    ]
    data = [["SPOT"], [1.5], ["1"], [AT], ["[]"], [None], [1], [True]]
    _write_raw(path, fields, data)
    with pytest.raises(ValueError, match="price: a numeric stored as double"):
        list(parquet_load.rows(path, table))


def test_other_columns_than_the_table_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "f3.parquet"
    table = _table(numeric_text=True)
    _write(path, table, _rows(TEXTS))
    other = Table("candles", "open_time", table.columns[:-1], ("market", "at"))
    with pytest.raises(ValueError, match="columns"):
        list(parquet_load.rows(path, other))


def test_normalized() -> None:
    assert parquet_load.normalized(None) is None
    assert format(parquet_load.normalized(Decimal("-0.000")), "f") == "0"
    assert format(parquet_load.normalized(Decimal("100.000")), "f") == "100"
    assert format(parquet_load.normalized(Decimal("0.10")), "f") == "0.1"
    with pytest.raises(TypeError):
        parquet_load.normalized(1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        parquet_load.normalized(Decimal("NaN"))
