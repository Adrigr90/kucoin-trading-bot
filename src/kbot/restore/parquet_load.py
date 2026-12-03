"""A day of the archive back into PostgreSQL: the inverse of the archiver (02 §13.1, point 4,
E4c-4a, point 3, step 3).

Each Parquet file of a generation goes into its partition with ``COPY``, once its SHA-256 has
been checked against ``market.archive_files`` of the restored database (point 2). The file's
own type decides how a ``numeric`` comes back, as in ``parquet.read_fingerprint``:

* **format 3** stores the exact text that PostgreSQL held, so it is loaded as that text, with
  its scale (``1.50`` stays ``1.50``);
* **formats 1 and 2** stored ``decimal128(38, 18)`` and ``decimal128(38, 24)``, which kept no
  scale of their own, so their values are loaded normalized (``1.5``). The content fingerprint
  normalizes every numeric, so it is the same either way.

A ``jsonb`` is stored as its JCS text, which PostgreSQL parses back; moments are UTC
microseconds. Nothing is rounded: a value that is not an exact finite decimal fails the
loading, and the caller's transaction is rolled back with it."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg import sql

from kbot.archive import parquet
from kbot.archive.archiver import Table
from kbot.archive.canonical import decimal_text

Convert = Callable[[Any], Any]


def normalized(value: Decimal | None) -> Decimal | None:
    """A numeric of formats 1 and 2, without the trailing zeros of its fixed scale."""
    if value is None:
        return None
    if not isinstance(value, Decimal):
        raise TypeError(f"not a decimal of the archive: {value!r}")
    return Decimal(decimal_text(value))


def _converters(file: pq.ParquetFile, table: Table) -> list[Convert | None]:
    names = [column.name for column in table.columns]
    if file.schema_arrow.names != names:
        raise ValueError(f"columns {file.schema_arrow.names}, expected {names}")
    converters: list[Convert | None] = []
    for i, column in enumerate(table.columns):
        kind = file.schema_arrow.field(i).type
        if column.sql_type != "numeric":
            converters.append(None)
        elif pa.types.is_string(kind) or pa.types.is_large_string(kind):
            converters.append(parquet.numeric_from_text)  # format 3: exact, with its scale
        elif pa.types.is_decimal(kind):
            converters.append(normalized)  # formats 1 and 2
        else:
            raise ValueError(f"{column.name}: a numeric stored as {kind}")
    return converters


def rows(path: Path, table: Table) -> Iterator[tuple[Any, ...]]:
    """The rows of one file of the archive, as PostgreSQL takes them back, in file order."""
    file = pq.ParquetFile(path)
    converters = _converters(file, table)
    for batch in file.iter_batches():
        data = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
        for i, convert in enumerate(converters):
            if convert is not None:
                data[i] = [convert(value) for value in data[i]]
        yield from zip(*data, strict=True)


def load(conn: psycopg.Connection, partition: str, table: Table, path: Path) -> int:
    """``COPY`` of one file into its partition of ``market``, which the caller has unsealed
    in its own transaction. Returns the rows loaded."""
    statement = sql.SQL("COPY market.{partition} ({columns}) FROM STDIN").format(
        partition=sql.Identifier(partition),
        columns=sql.SQL(", ").join(sql.Identifier(column.name) for column in table.columns),
    )
    loaded = 0
    with conn.cursor() as cursor, cursor.copy(statement) as copy:
        for row in rows(path, table):
            copy.write_row(row)
            loaded += 1
    return loaded
