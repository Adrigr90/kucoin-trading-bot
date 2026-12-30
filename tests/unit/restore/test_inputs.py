"""The inputs of a restore and their authentication (02 §13.1, point 4, E4c-4a, point 2)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from kbot.core.instancia import INSTANCES
from kbot.restore import inputs
from kbot.restore.inputs import Refused

HOT = "caliente-20261204T094000Z"
DAY = "dia-2026-11-29"
GLOBALS = "globales-20261203T065550Z"
KEY = "age1" + "q" * 58


def _copy(
    directory: Path, name: str, plain: bytes, encrypted: str = "e" * 64, **said: Any
) -> dict[str, Any]:
    """A plain dump and its manifest on disk, and the entry of the register for them."""
    dump = directory / (name + inputs.DUMP_SUFFIX)
    manifest = directory / (name + inputs.MANIFEST_SUFFIX)
    dump.write_bytes(plain)
    sha_plain = inputs.sha256_file(dump)
    text = {"nombre": name, "volcado": {"sha256_claro": sha_plain}}
    said = said or {"instancia": "kucoin"}
    manifest.write_text(json.dumps(text | said), encoding="utf-8")
    return {
        "copia": name,
        "sha256_claro": sha_plain,
        "sha256_cifrado": encrypted,
        "sha256_manifiesto": inputs.sha256_file(manifest),
    }


def _paths(directory: Path, name: str) -> tuple[Path, Path]:
    return directory / (name + inputs.DUMP_SUFFIX), directory / (name + inputs.MANIFEST_SUFFIX)


def test_a_private_copy_is_a_new_file_with_its_own_sha256(tmp_path: Path) -> None:
    source = tmp_path / "a"
    source.write_bytes(b"x" * 3000)
    target = tmp_path / "b"
    assert inputs.private_copy(source, target, limit=4000) == inputs.sha256_file(source)
    assert target.read_bytes() == source.read_bytes()
    with pytest.raises(FileExistsError):
        inputs.private_copy(source, target, limit=4000)  # never over an existing file


def test_a_private_copy_refuses_more_than_its_limit_and_leaves_nothing(tmp_path: Path) -> None:
    source = tmp_path / "a"
    source.write_bytes(b"x" * 3000)
    with pytest.raises(Refused, match="over the limit"):
        inputs.private_copy(source, tmp_path / "b", limit=2999)
    assert not (tmp_path / "b").exists()


def test_a_private_copy_refuses_a_directory(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    with pytest.raises(Refused):
        inputs.private_copy(tmp_path / "d", tmp_path / "b", limit=10)
    assert not (tmp_path / "b").exists()


@pytest.mark.skipif(os.name == "nt", reason="links are refused on the Linux server")
def test_a_private_copy_never_follows_a_link(tmp_path: Path) -> None:
    (tmp_path / "secret").write_bytes(b"not for the restore")
    (tmp_path / "link").symlink_to(tmp_path / "secret")
    with pytest.raises(Refused, match="regular file"):
        inputs.private_copy(tmp_path / "link", tmp_path / "b", limit=100)
    assert not (tmp_path / "b").exists()


def test_a_registered_dump_is_authenticated(tmp_path: Path) -> None:
    entry = _copy(tmp_path, HOT, b"plain dump")
    manifest = inputs.authenticate_dump([entry], HOT, *_paths(tmp_path, HOT))
    assert manifest["nombre"] == HOT


def test_one_bit_changed_in_the_dump_is_refused(tmp_path: Path) -> None:
    entry = _copy(tmp_path, HOT, b"plain dump")
    dump, manifest = _paths(tmp_path, HOT)
    dump.write_bytes(b"plain dumq")
    with pytest.raises(Refused, match="not the registered one"):
        inputs.authenticate_dump([entry], HOT, dump, manifest)


def test_a_changed_manifest_is_refused(tmp_path: Path) -> None:
    entry = _copy(tmp_path, HOT, b"plain dump")
    dump, manifest = _paths(tmp_path, HOT)
    manifest.write_text(manifest.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(Refused, match="vouches for this manifest"):
        inputs.authenticate_dump([entry], HOT, dump, manifest)


def test_the_entry_of_another_copy_is_refused(tmp_path: Path) -> None:
    entry = _copy(tmp_path, HOT, b"plain dump")
    with pytest.raises(Refused):
        inputs.authenticate_dump([entry], "caliente-20261204T084000Z", *_paths(tmp_path, HOT))


KRAKEN = INSTANCES["kraken"]


@pytest.mark.parametrize(
    ("said", "ours", "krakens"),
    [
        ({"instancia": "kucoin"}, True, False),
        ({"instancia": "kraken"}, False, True),
        ({"instancia": "otra"}, False, False),
        ({"instancia": None}, False, False),
        # those of before there were two: KuCoin's, by their head
        ({"versiones": {"alembic": ["0005"]}}, True, False),
        ({"versiones": {"alembic": ["0010"]}}, True, False),
        ({"versiones": {"alembic": ["0011"]}}, False, False),
        ({"versiones": {"alembic": ["0011_kraken"]}}, False, False),
        ({"versiones": {"alembic": ["0010", "0011"]}}, False, False),
        ({"versiones": {"alembic": [None]}}, False, False),
        ({"versiones": {"alembic": []}}, False, False),
        ({"versiones": {}}, False, False),
        ({"versiones": None}, False, False),
        ({"clase": "caliente"}, False, False),
        # what it says is worth more than its head
        ({"instancia": "kraken", "versiones": {"alembic": ["0005"]}}, False, True),
    ],
)
def test_a_copy_is_restored_only_where_it_is_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, said: Any, ours: bool, krakens: bool
) -> None:
    """KI1: a manifest of the other installation, or one that does not say of which it is."""
    entry = _copy(tmp_path, HOT, b"plain dump", **said)
    for here, good in ((INSTANCES["kucoin"], ours), (KRAKEN, krakens)):
        monkeypatch.setattr(inputs, "INSTANCE", here)
        if good:
            assert inputs.authenticate_dump([entry], HOT, *_paths(tmp_path, HOT))
        else:
            with pytest.raises(Refused, match=r"installation|a copy of"):
                inputs.authenticate_dump([entry], HOT, *_paths(tmp_path, HOT))


def test_a_manifest_that_disagrees_with_the_register_is_refused(tmp_path: Path) -> None:
    entry = _copy(tmp_path, HOT, b"plain dump")
    entry["sha256_claro"] = inputs.sha256_file(_paths(tmp_path, HOT)[0])
    dump, manifest = _paths(tmp_path, HOT)
    manifest.write_text(
        json.dumps({"nombre": HOT, "volcado": {"sha256_claro": "0" * 64}}), encoding="utf-8"
    )
    entry["sha256_manifiesto"] = inputs.sha256_file(manifest)
    with pytest.raises(Refused, match="disagree"):
        inputs.authenticate_dump([entry], HOT, dump, manifest)


def test_the_day_copy_that_the_hot_copy_pins_is_authenticated(tmp_path: Path) -> None:
    entry = _copy(tmp_path, DAY, b"day", encrypted="c" * 64)
    remade = dict(entry, sha256_cifrado="d" * 64, sha256_claro="f" * 64)  # made again
    pinned = {"copia": DAY, "sha256": "c" * 64, "sha256_manifiesto": entry["sha256_manifiesto"]}
    manifest = inputs.authenticate_day_copy([remade, entry], pinned, *_paths(tmp_path, DAY))
    assert manifest["nombre"] == DAY


def test_a_day_copy_made_again_is_not_the_pinned_one(tmp_path: Path) -> None:
    entry = _copy(tmp_path, DAY, b"day", encrypted="d" * 64)
    pinned = {"copia": DAY, "sha256": "c" * 64, "sha256_manifiesto": entry["sha256_manifiesto"]}
    with pytest.raises(Refused, match="pinned day copy"):
        inputs.authenticate_day_copy([entry], pinned, *_paths(tmp_path, DAY))


def test_a_day_copy_with_another_manifest_is_not_the_pinned_one(tmp_path: Path) -> None:
    entry = _copy(tmp_path, DAY, b"day", encrypted="c" * 64)
    pinned = {"copia": DAY, "sha256": "c" * 64, "sha256_manifiesto": "0" * 64}
    with pytest.raises(Refused, match="that the hot copy pins"):
        inputs.authenticate_day_copy([entry], pinned, *_paths(tmp_path, DAY))


def _request(**changes: Any) -> dict[str, Any]:
    names = (HOT, GLOBALS, DAY)
    request: dict[str, Any] = {
        "formato": inputs.REQUEST_FORMAT,
        "id": "20261204T101500Z-1a2b3c4d",
        "caliente": HOT,
        "globales": GLOBALS,
        "copias_de_dia": [DAY],
        "archivos": {
            n + suffix: "a" * 64
            for n in names
            for suffix in (inputs.DUMP_SUFFIX, inputs.MANIFEST_SUFFIX)
        },
        "identidad": KEY,
        "horas": {"inicio": "2026-12-04T10:15:00Z"},
    }
    request.update(changes)
    return request


def test_a_well_formed_request() -> None:
    request = inputs.parse_request(json.dumps(_request()), "20261204T101500Z-1a2b3c4d")
    assert request.copies() == (HOT, GLOBALS, DAY)
    assert request.identity == KEY


@pytest.mark.parametrize(
    ("changes", "directory"),
    [
        ({"formato": "otro"}, "20261204T101500Z-1a2b3c4d"),
        ({}, "20261204T101500Z-ffffffff"),  # another directory
        ({"id": "../x"}, "../x"),
        ({"caliente": "previa-20261204T094000Z"}, "20261204T101500Z-1a2b3c4d"),
        ({"copias_de_dia": ["dia-2026-11-29", "dia-2026-11-29"]}, "20261204T101500Z-1a2b3c4d"),
        ({"copias_de_dia": ["../dia-2026-11-29"]}, "20261204T101500Z-1a2b3c4d"),
        ({"archivos": {}}, "20261204T101500Z-1a2b3c4d"),
        ({"identidad": "AGE-SECRET-KEY-1"}, "20261204T101500Z-1a2b3c4d"),
        ({"horas": "now"}, "20261204T101500Z-1a2b3c4d"),
    ],
)
def test_a_request_that_is_not_well_formed_is_refused(changes: dict, directory: str) -> None:
    with pytest.raises(Refused):
        inputs.parse_request(json.dumps(_request(**changes)), directory)


def test_a_file_outside_the_copies_or_a_bad_digest_is_refused() -> None:
    request = _request()
    request["archivos"]["../../etc/passwd"] = "a" * 64
    with pytest.raises(Refused, match="exactly the two files"):
        inputs.parse_request(json.dumps(request), "20261204T101500Z-1a2b3c4d")
    request = _request()
    request["archivos"][HOT + inputs.DUMP_SUFFIX] = "not hex"
    with pytest.raises(Refused, match="SHA-256"):
        inputs.parse_request(json.dumps(request), "20261204T101500Z-1a2b3c4d")


def test_a_request_that_is_not_json_is_refused() -> None:
    with pytest.raises(Refused, match="not JSON"):
        inputs.parse_request("{", "20261204T101500Z-1a2b3c4d")
