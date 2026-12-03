"""The life of a request (02 §13.1, point 4, E4c-4a, point 4; E4C4-03 and E4C4-04)."""

from __future__ import annotations

import errno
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
    """As the PC: everything into ``<id>.parcial/``, then that directory renamed at once."""
    directory = paths.uploads / f"{request_id}.parcial"
    directory.mkdir()
    (directory / "caliente.volcado").write_bytes(b"plain")
    (directory / "pedido.json").write_text("{}", encoding="utf-8")
    if not published:
        return directory
    return directory.rename(paths.uploads / request_id)


def test_only_a_published_request_is_pending(paths: Paths) -> None:
    _upload(paths, ID)
    _upload(paths, OTHER, published=False)  # still uploading: not yet a request
    (paths.uploads / "otra-cosa").mkdir()
    without = paths.uploads / "20261204T101700Z-00000000"
    without.mkdir()  # a published directory without its request is not one either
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


def test_an_old_upload_never_published_goes_and_a_recent_one_stays(paths: Paths) -> None:
    old = _upload(paths, ID, published=False)
    recent = _upload(paths, OTHER, published=False)
    stray = paths.uploads / "suelto.txt"
    stray.write_text("x", encoding="utf-8")
    stamp = (datetime.now(UTC) - timedelta(hours=25)).timestamp()
    for path in (old, stray):
        os.utime(path, (stamp, stamp))
    pedidos.sanitize(paths, running=False)
    assert not old.exists() and not stray.exists() and recent.exists()


def test_an_old_published_request_is_left_for_the_unit(paths: Paths) -> None:
    published = _upload(paths, ID)
    stamp = (datetime.now(UTC) - timedelta(hours=25)).timestamp()
    os.utime(published, (stamp, stamp))
    pedidos.sanitize(paths, running=False)
    assert pedidos.pending(paths) == [ID]


def test_a_cut_rehearsal_is_confirmed_as_cut_and_never_published(paths: Paths) -> None:
    rehearsal = "ensayo-20261205T040500Z"
    pedidos.set_state(paths, rehearsal, "preparando", tipo="ensayo")
    assert f"{rehearsal}: confirmed as cut" in pedidos.sanitize(paths, running=False)
    assert pedidos.state(paths, rehearsal)["estado"] == "cortada"
    kept = json.loads((paths.results / f"{rehearsal}.json").read_text(encoding="utf-8"))
    assert kept["estado"] == "cortada" and kept["tipo"] == "ensayo"
    assert not (paths.published / f"{rehearsal}.json").exists(), "the PC never sees it"
    assert pedidos.sanitize(paths, running=False) == []


def test_two_requests_are_taken_one_after_the_other_in_their_order(paths: Paths) -> None:
    _upload(paths, OTHER)
    _upload(paths, ID)
    assert pedidos.pending(paths) == [ID, OTHER]
    for request_id in pedidos.pending(paths):
        assert pedidos.take(paths, request_id)
    assert sorted(p.name for p in paths.taken.iterdir()) == [ID, OTHER]


def _failing_directory_sync(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, after: int = 0
) -> dict[str, int]:
    """The fsync of the directory of the states fails while ``on``, from the call after the
    first ``after`` ones: what was renamed there is visible, but perhaps not on the disk
    (E4C4-10). ``confirm`` syncs it twice: after the private result, after the state."""
    failing = {"on": 1, "after": after, "calls": 0}
    real = pedidos._sync

    def sync(path: Path) -> None:
        if failing["on"] and path == paths.states:
            failing["calls"] += 1
            if failing["calls"] > failing["after"]:
                raise OSError(errno.EIO, "fsync of the directory failed")
        real(path)

    monkeypatch.setattr(pedidos, "_sync", sync)
    return failing


def _offered(paths: Paths) -> str | None:
    """What the readers of the server see as final (E4c-4b, the check of the rehearsal)."""
    path = paths.results / f"{ID}.json"
    return json.loads(path.read_text(encoding="utf-8"))["estado"] if path.exists() else None


def _published_state(paths: Paths) -> str | None:
    path = paths.published / f"{ID}.json"
    return json.loads(path.read_text(encoding="utf-8"))["estado"] if path.exists() else None


def _restoring(paths: Paths) -> bytes:
    _upload(paths, ID)
    pedidos.take(paths, ID)
    pedidos.set_state(paths, ID, "restaurando")
    return (paths.states / f"{ID}.json").read_bytes()  # durable


def test_a_terminal_state_not_yet_durable_is_not_offered_and_a_cut_never_replaces_it(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E4C4-10, the sequence of the review: the last fsync of the confirmation fails; a
    recovery sees ``completa`` while the disk still fails; the power goes, and the older
    durable state comes back; the next recovery. Nothing was offered nor published before it
    was durable, so what any reader sees is ``cortada`` from the start, and it never changes."""
    durable = _restoring(paths)
    failing = _failing_directory_sync(paths, monkeypatch, after=1)
    with pytest.raises(OSError):
        pedidos.confirm(paths, ID, {"estado": "completa"})
    assert pedidos.state(paths, ID)["estado"] == "completa", "visible, not durable"
    assert _offered(paths) is None and _published_state(paths) is None
    failing["after"] = failing["calls"]  # the disk still fails
    done = pedidos.sanitize(paths, running=False)
    assert any("not offered nor published, not durable yet" in line for line in done), done
    assert _offered(paths) is None and _published_state(paths) is None
    (paths.states / f"{ID}.json").write_bytes(durable)  # the power went: the older one is back
    failing["on"] = 0
    pedidos.sanitize(paths, running=False)
    assert _offered(paths) == "cortada" and _published_state(paths) == "cortada"
    pedidos.sanitize(paths, running=False)
    assert _offered(paths) == "cortada" and _published_state(paths) == "cortada"


def test_a_terminal_state_made_durable_by_the_recovery_is_offered_published_and_kept(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _restoring(paths)
    failing = _failing_directory_sync(paths, monkeypatch, after=1)
    with pytest.raises(OSError):
        pedidos.confirm(paths, ID, {"estado": "completa"})
    failing["on"] = 0
    done = pedidos.sanitize(paths, running=False)
    assert f"{ID}: offered" in done and f"{ID}: published" in done, done
    assert _offered(paths) == "completa" and _published_state(paths) == "completa"
    assert pedidos.state(paths, ID)["publicado"] is True
    assert pedidos.sanitize(paths, running=False) == []
    assert _offered(paths) == "completa"


class _Cut(BaseException):
    """The server stops here."""


def test_a_cut_between_the_result_and_its_state_offers_nothing_until_it_is_cut(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E4C4-13: the cut the review injected between the two writes of the confirmation. The
    result waits private; no reader of the server, nor the PC, sees ``completa``; the recovery
    offers ``cortada``, the only result anyone ever sees."""
    _restoring(paths)
    real = pedidos.set_state

    def cut(paths_: Paths, request_id: str, estado: str, **extra: object) -> object:
        if estado in pedidos.TERMINAL and extra.get("confirmado"):
            raise _Cut
        return real(paths_, request_id, estado, **extra)

    monkeypatch.setattr(pedidos, "set_state", cut)
    with pytest.raises(_Cut):
        pedidos.confirm(paths, ID, {"estado": "completa"})
    monkeypatch.setattr(pedidos, "set_state", real)
    assert paths.private_result(ID).exists(), "the result waits where no reader looks"
    assert _offered(paths) is None and _published_state(paths) is None
    assert f"{ID}: cortada" in pedidos.sanitize(paths, running=False)
    assert _offered(paths) == "cortada" and _published_state(paths) == "cortada"


def test_an_offered_result_never_changes(paths: Paths) -> None:
    _restoring(paths)
    pedidos.confirm(paths, ID, {"estado": "completa"})
    assert _offered(paths) == "completa"
    paths.private_result(ID).write_text('{"estado": "completa", "otro": 1}', encoding="utf-8")
    with pytest.raises(StateError):
        pedidos.offer(paths, ID)
    assert _offered(paths) == "completa"


def test_only_a_confirmed_terminal_state_with_its_own_result_is_offered_or_published(
    paths: Paths,
) -> None:
    _upload(paths, ID)
    pedidos.take(paths, ID)
    for step in (pedidos.offer, pedidos.publish):
        with pytest.raises(StateError):
            step(paths, ID)
    pedidos.confirm(paths, ID, {"estado": "completa"})
    paths.private_result(ID).write_text('{"estado": "parcial"}', encoding="utf-8")
    with pytest.raises(StateError):
        pedidos.publish(paths, ID)
    assert _published_state(paths) is None
