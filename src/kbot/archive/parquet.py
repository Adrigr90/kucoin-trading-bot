"""Parquet files of the archive (spec 02 §3.9): exact types, zstd, written and read back.

Format 3 (3 December 2026, E4C3-33): in the archive, a ``numeric`` is its exact text, as
PostgreSQL holds it: with its scale and without exponent (``1.50``, ``0.00000010``). Nothing
limits its digits and nothing is rounded. Moments are UTC microseconds, and ``jsonb`` is
stored as its JCS text, so the content fingerprint of the file read back is the same as that
of the rows read from PostgreSQL: a numeric text is read back as a ``Decimal``, and anything
but a finite decimal without exponent fails the reading.

Why: KuCoin sends WebSocket turnovers with up to 34 significant digits (29 decimals measured),
the order book notionals that kbot computes already reach 24 decimals, and volumes 12 integer
digits. No ``decimal128(38, s)`` holds them all, and DuckDB reads a wider decimal as a
``DOUBLE``, losing digits (review DC-01). In DuckDB the text arrives as ``VARCHAR``; a reader
that computes with it as a decimal converts it only through ``checked_decimal``, because a
``CAST`` of a text to a decimal rounds without an error.

Formats 1 and 2 (``decimal128(38, 18)`` and ``decimal128(38, 24)``) stay as they were written,
and their files read back as the same exact decimals. A ``Column`` without ``numeric_text``
keeps the ``decimal128(38, 24)`` of format 2: so writes the history of the PC
(``kbot.history``), where a value that does not fit makes the write fail (``pyarrow`` raises
``ArrowInvalid``), never rounded. Files of different formats never go together in one DuckDB
reading, which takes the types of its first file (DC-02): ``check_duckdb`` refuses it.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from kbot.archive.canonical import Fingerprint

FORMAT_VERSION = "3"
COMPRESSION = "zstd"
COMPRESSION_LEVEL = 3  # provisional until the measurement of point 66 (stage E3c)

# A numeric of format 3: an optional minus, digits, and optionally a point and digits.
_NUMERIC_TEXT = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")

ARROW_TYPES: dict[str, pa.DataType] = {
    "numeric": pa.decimal128(38, 24),
    "timestamp with time zone": pa.timestamp("us", tz="UTC"),
    "text": pa.string(),
    "jsonb": pa.string(),
    "smallint": pa.int16(),
    "integer": pa.int32(),
    "bigint": pa.int64(),
    "boolean": pa.bool_(),
    "date": pa.date32(),
}


@dataclass(frozen=True)
class Column:
    name: str
    sql_type: str  # as format_type() names it
    numeric_text: bool = False  # format 3 of the archive: a numeric as its exact text

    @property
    def arrow_type(self) -> pa.DataType:
        if self.numeric_text and self.sql_type == "numeric":
            return pa.string()
        try:
            return ARROW_TYPES[self.sql_type]
        except KeyError:
            raise TypeError(f"{self.name}: no Parquet type for {self.sql_type}") from None

    def values(self, data: list[Any]) -> list[Any]:
        """The values of one column as the file stores them."""
        if self.numeric_text and self.sql_type == "numeric":
            return [numeric_text(v) for v in data]
        return data


def numeric_text(value: Any) -> str | None:
    """A numeric as format 3 stores it: its exact text, with its scale and no exponent."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, Decimal | int):
        raise TypeError(f"not a numeric: {value!r}")
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError(f"not a finite number: {number}")
    return format(number, "f")


def numeric_from_text(text: Any) -> Decimal | None:
    """The numeric that a text of format 3 holds; anything else fails the reading."""
    if text is None:
        return None
    if not isinstance(text, str) or not _NUMERIC_TEXT.fullmatch(text):
        raise ValueError(f"not an exact decimal of the archive: {text!r}")
    return Decimal(text)


def schema(columns: Sequence[Column], metadata: dict[str, str]) -> pa.Schema:
    fields = [pa.field(c.name, c.arrow_type) for c in columns]
    return pa.schema(fields, metadata={k.encode(): v.encode() for k, v in metadata.items()})


def write(
    path: Path,
    columns: Sequence[Column],
    batches: Iterable[Sequence[Sequence[Any]]],
    metadata: dict[str, str],
) -> Fingerprint:
    """Writes the rows, in batches already in primary key order, and returns their
    fingerprint. The file is synced to disk before returning."""
    target = schema(columns, metadata)
    fingerprint = Fingerprint([c.name for c in columns])
    with pq.ParquetWriter(
        path, target, compression=COMPRESSION, compression_level=COMPRESSION_LEVEL
    ) as writer:
        wrote = False
        for rows in batches:
            if not rows:
                continue
            for row in rows:
                fingerprint.add(row)
            arrays = [
                pa.array(column.values([row[i] for row in rows]), type=column.arrow_type)
                for i, column in enumerate(columns)
            ]
            writer.write_table(pa.Table.from_arrays(arrays, schema=target))
            wrote = True
        if not wrote:
            writer.write_table(target.empty_table())
    sync(path)
    return fingerprint


def read_fingerprint(path: Path, columns: Sequence[Column]) -> Fingerprint:
    """The fingerprint of a file read back, with the same serialization as the rows it was
    written from."""
    parquet = pq.ParquetFile(path)
    names = [c.name for c in columns]
    if parquet.schema_arrow.names != names:
        raise ValueError(f"{path.name}: columns {parquet.schema_arrow.names}, expected {names}")
    # A numeric stored as text (format 3) is read back as the Decimal it holds; one stored as
    # a decimal (formats 1 and 2) already is one. The file's own type decides, not the column.
    as_text = {
        i
        for i, column in enumerate(columns)
        if column.sql_type == "numeric" and pa.types.is_string(parquet.schema_arrow.field(i).type)
    }
    fingerprint = Fingerprint(names)
    for batch in parquet.iter_batches():
        columns_data = [
            [numeric_from_text(v) for v in batch.column(i).to_pylist()]
            if i in as_text
            else batch.column(i).to_pylist()
            for i in range(batch.num_columns)
        ]
        for row in zip(*columns_data, strict=True):
            fingerprint.add(row)
    return fingerprint


def check_duckdb(connection: Any, paths: Iterable[str | Path]) -> None:
    """Before computing in DuckDB with the Parquet files that one query reads together: read
    as the query reads them (``read_parquet`` over the same list, in its order and without
    options), every decimal of every file, also inside lists and structs, must reach DuckDB
    with its own type, and nothing else may become a decimal. Otherwise this raises
    ``ValueError`` and nothing is computed.

    DuckDB 2.0 changes decimals without an error. It reads a precision over 38 as a
    ``DOUBLE`` (review DC-01). It reads several files with the types of the first one, so
    after an empty file of format 1 the values of format 2 come back with 18 decimals, and
    ``union_by_name`` rounds them too, in either order (DC-02). A text or a ``DOUBLE`` in a
    file read after one with a decimal is cast to that decimal, and rounded. No later ``CAST``
    brings the digits back. ``connection`` is a DuckDB connection; DuckDB is a development
    dependency, the server never reads the archive with it."""
    names = [str(path) for path in paths]
    if not names:
        return
    relation = connection.sql("SELECT * FROM read_parquet(?)", params=[names])
    read = _leaves(relation.limit(0).to_arrow_table().schema)
    for name in dict.fromkeys(names):
        held = _leaves(pq.read_schema(name))
        changed = [
            f"{place} is {held.get(place, 'missing')} in the file"
            f" and {read.get(place, 'missing')} in DuckDB"
            for place in sorted(held.keys() | read.keys())
            if (_decimal(held.get(place)) or _decimal(read.get(place)))
            and held.get(place) != read.get(place)
        ]
        if changed:
            raise ValueError(f"{name}: {'; '.join(changed)}, so it would not be read exactly")


def checked_decimal(
    connection: Any,
    paths: Iterable[str | Path],
    column: str,
    precision: int = 38,
    scale: int = 24,
) -> str:
    """The DuckDB expression that turns a numeric of format 3 (its text) into
    ``DECIMAL(precision, scale)``, for ``1 <= precision <= 38`` and ``0 <= scale <= precision``,
    returned only once every value of ``column`` in the files that the query reads together is
    known to fit: no more integer digits than ``precision - scale`` and no more decimals than
    ``scale``. With no room for integer digits (``scale == precision``), only a ``0`` may
    stand before the point (``0.125`` fits ``DECIMAL(3, 3)``, ``1`` does not; review DC-07).
    The decimals are counted as written, trailing zeros too: the check never assumes that a
    digit can be dropped. Otherwise this raises ``ValueError`` and nothing is computed,
    because DuckDB rounds a text with more decimals when it casts it, without an error
    (review DC-01). Run ``check_duckdb`` on the same list of files first, in the same order."""
    if not (1 <= precision <= 38 and 0 <= scale <= precision):
        raise ValueError(f"no DECIMAL({precision}, {scale}) to read the archive with")
    names = [str(path) for path in paths]
    quoted = '"' + column.replace('"', '""') + '"'
    whole = precision - scale
    integer = f"-?[0-9]{{1,{whole}}}" if whole else "-?0"
    fits = integer + (f"([.][0-9]{{1,{scale}}})?" if scale else "")
    relation = connection.sql(f"SELECT {quoted} FROM read_parquet(?)", params=[names])  # noqa: S608
    kind = relation.limit(0).to_arrow_table().schema.field(0).type
    if not (pa.types.is_string(kind) or pa.types.is_large_string(kind)):
        raise ValueError(f"{column} is {kind} in this reading, not the text of format 3")
    rows = connection.sql(
        f"SELECT count(*) FROM read_parquet(?) WHERE {quoted} IS NOT NULL"  # noqa: S608
        f" AND NOT regexp_full_match({quoted}, ?)",
        params=[names, fits],
    ).fetchall()
    outside = int(rows[0][0]) if rows else 0
    if outside:
        raise ValueError(
            f"{column}: {outside} values do not fit DECIMAL({precision}, {scale}),"
            " and the cast would round them"
        )
    return f"CAST({quoted} AS DECIMAL({precision}, {scale}))"


def _decimal(kind: pa.DataType | None) -> bool:
    return kind is not None and pa.types.is_decimal(kind)


_LISTS = (
    pa.types.is_list,
    pa.types.is_large_list,
    pa.types.is_fixed_size_list,
    pa.types.is_list_view,
    pa.types.is_large_list_view,
)


def _leaves(schema: pa.Schema) -> dict[str, pa.DataType]:
    """The type of every value of a schema by its place: a column, a field of a struct
    (``column.field``) or the items of a list of any kind (``column[]``), whatever name the
    writer gave them (``item`` in ``pyarrow``, ``l`` in DuckDB)."""
    leaves: dict[str, pa.DataType] = {}
    pending = [(field.name, field.type) for field in schema]
    while pending:
        place, kind = pending.pop()
        if pa.types.is_struct(kind):
            fields = [kind.field(i) for i in range(kind.num_fields)]
            pending += [(f"{place}.{field.name}", field.type) for field in fields]
        elif any(is_list(kind) for is_list in _LISTS):
            pending.append((f"{place}[]", kind.value_type))
        else:
            leaves[place] = kind
    return leaves


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sync(path: Path) -> None:
    """Flushes a file, or the entries of a directory, to the disk. Every error of the system
    is raised (review of E3b, E3b-02): a generation is published only after all its syncs.
    The one exception is a directory on Windows, which cannot be opened to sync it; the
    archive runs on the Linux server, and Windows is only the owner's PC for tests."""
    if path.is_dir() and os.name == "nt":
        return
    # A file is opened for writing too: Windows refuses to sync a read-only descriptor.
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) if path.is_dir() else os.O_RDWR
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
