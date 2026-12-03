"""The life of a request (02 §13.1, point 4, E4c-4a, point 4; E4C4-03 and E4C4-04)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kbot.restore import pedidos
from kbot.restore.pedidos import Paths, StateError

ID = "20261204T101500Z-1a2b3c4d"
OTHER = "20261204T101600Z-ffffffff"


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    found = Paths(image=tmp_path / "imagen", restore=tmp_path / "restore")
    for directory in (
        found.uploads,
        found.taken,
        found.published,
        found.states,
        found.results,
        found.inputs,
    ):
        directory.mkdir(parents=True)
    return found


def _upload(paths: Paths, request_id: str, published: bool = True) -> Path:
    directory = paths.uploads / request_id
    directory.mkdir()
    (directory / "caliente.volcado").write_bytes(b"plain")
    if published:
        (directory / "pedido.json").write_text("{}", encoding="utf-8")
    else:
        (directory / "pedido.json.parcial").write_text("{}", encoding="utf-8")
    return directory


def test_only_a_published_request_is_pending(paths: Paths) -> None:
    _upload(paths, ID)
    _upload(paths, OTHER, published=False)  # still uploading: not yet a request
    (paths.uploads / "otra-cosa").mkdir()
    assert pedidos.pending(paths) == [ID]


def test_taking_a_request_moves_it_out_of_the_uploads_with_its_state(paths: Paths) -> None:
    _upload(paths, ID)
    assert pedidos.take(paths, ID) is True
    assert not (paths.uploads / ID).exists(), "the trigger is consumed"
    assert (paths.taken / ID / "caliente.volcado").read_bytes() == b"plain"
    assert pedidos.state(paths, ID)["estado"] == "tomado"
    assert pedidos.pending(paths) == []


def test_a_repeated_identifier_is_removed_without_touching_its_state(paths: Paths) -> None:
    _upload(paths, ID)
    pedidos.take(paths, ID)
    pedidos.confirm(paths, ID, {"estado": "completa"})
    before = pedidos.state(paths, ID)
    _upload(paths, ID)  # the same identifier again
    assert pedidos.take(paths, ID) is False
    assert not (paths.uploads / ID).exists()
    assert pedidos.state(paths, ID) == before


def test_a_terminal_state_is_never_overwritten(paths: Paths) -> None:
    _upload(paths, ID)
    pedidos.take(paths, ID)
    pedidos.confirm(paths, ID, {"estado": "parcial"})
    with pytest.raises(StateError):
        pedidos.set_state(paths, ID, "completa")
    with pytest.raises(StateError):
        pedidos.confirm(paths, ID, {"estado": "completa"})
    assert pedidos.state(paths, ID)["estado"] == "parcial"


def test_a_result_must_be_terminal_to_be_confirmed(paths: Paths) -> None:
    _upload(paths, ID)
    pedidos.take(paths, ID)
    with pytest.raises(ValueError, match="not a terminal state"):
        pedidos.confirm(paths, ID, {"estado": "restaurando"})


def test_confirm_clean_then_publish(paths: Paths) -> None:
    _upload(paths, ID)
    pedidos.take(paths, ID)
    (paths.inputs / ID).mkdir()
    (paths.inputs / ID / "x.parquet").write_bytes(b"p")
    pedidos.confirm(paths, ID, {"estado": "completa", "copia": "caliente-x"})
    assert not (paths.published / f"{ID}.json").exists(), "nothing visible before the cleaning"
    pedidos.clean(paths, ID)
    assert not (paths.taken / ID).exists() and not (paths.inputs / ID).exists()
    pedidos.publish(paths, ID)
    published = json.loads((paths.published / f"{ID}.json").read_text(encoding="utf-8"))
    assert published["estado"] == "completa"
    assert pedidos.state(paths, ID)["publicado"] is True


def test_a_cut_between_confirming_and_cleaning_is_recovered_without_a_new_request(
    paths: Paths,
) -> None:
    _upload(paths, ID)
    pedidos.take(paths, ID)
    (paths.inputs / ID).mkdir()
    pedidos.confirm(paths, ID, {"estado": "completa"})
    # the server stops here: the inputs, plain, are still there and nothing is published
    done = pedidos.sanitize(paths, running=False)
    assert f"{ID}: cleaned" in done and f"{ID}: published" in done
    assert not (paths.taken / ID).exists() and not (paths.inputs / ID).exists()
    assert (paths.published / f"{ID}.json").exists()
    assert pedidos.sanitize(paths, running=False) == [], "and it does it once"


def test_a_run_cut_in_the_middle_becomes_cortada_and_is_never_resumed(paths: Paths) -> None:
    _upload(paths, ID)
    pedidos.take(paths, ID)
    pedidos.set_state(paths, ID, "restaurando")
    assert pedidos.sanitize(paths, running=True) == [], "a run under way is left alone"
    done = pedidos.sanitize(paths, running=False)
    assert f"{ID}: cortada" in done
    assert pedidos.state(paths, ID)["estado"] == "cortada"
    assert not (paths.taken / ID).exists()
    published = json.loads((paths.published / f"{ID}.json").read_text(encoding="utf-8"))
    assert published["estado"] == "cortada"
    assert pedidos.pending(paths) == []


def test_an_old_upload_without_request_goes_and_a_recent_one_stays(paths: Paths) -> None:
    old = _upload(paths, ID, published=False)
    recent = _upload(paths, OTHER, published=False)
    stamp = (datetime.now(UTC) - timedelta(hours=25)).timestamp()
    os.utime(old, (stamp, stamp))
    pedidos.sanitize(paths, running=False)
    assert not old.exists() and recent.exists()


def test_two_requests_are_taken_one_after_the_other_in_their_order(paths: Paths) -> None:
    _upload(paths, OTHER)
    _upload(paths, ID)
    assert pedidos.pending(paths) == [ID, OTHER]
    for request_id in pedidos.pending(paths):
        assert pedidos.take(paths, request_id)
    assert sorted(p.name for p in paths.taken.iterdir()) == [ID, OTHER]
