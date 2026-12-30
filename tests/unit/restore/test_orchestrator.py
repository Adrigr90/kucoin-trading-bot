"""The requests of the integral restore and the rehearsal, as ``root`` (02 §13.1, point 4,
E4c-4a, points 1, 2, 4 and 5; E4C4-01 to E4C4-07), on the server of ``world``."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kbot.restore import orchestrator, pedidos
from kbot.restore.orchestrator import Estimate, admit, estimate
from tests.unit.restore.world import (
    GENERATED,
    GENERATIONS,
    GLOBALS,
    HOT,
    IDENTITY,
    FakeRunner,
    World,
    sha256,
)

ID = "20261204T101500Z-1a2b3c4d"
OTHER = "20261204T101600Z-ffffffff"
needs_flock = pytest.mark.skipif(sys.platform == "win32", reason="the lock of the server: flock")


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _published(world: World, request_id: str) -> dict:
    path = world.server.paths.published / f"{request_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _left_plain(world: World, request_id: str) -> list[str]:
    """Whatever of the run is still on the disk, plain (R4)."""
    paths = world.server.paths
    left = [str(p) for p in (paths.taken / request_id, paths.inputs / request_id) if p.exists()]
    left += [str(p) for p in paths.isolated.iterdir()]
    return left


def test_a_request_restores_complete_and_is_published_after_the_cleaning(world: World) -> None:
    world.upload(ID)
    runner = FakeRunner(world)
    assert orchestrator.handle(world.server, runner, ID) == "completa"
    assert runner.violations == []
    plan = runner.plans[0]
    assert plan["muestra"] is False and plan["tipo"] == "integral"
    assert sorted(plan["copias_de_dia"]) == ["2026-11-21", "2026-11-22"]
    assert sorted(plan["parquet"]) == sorted(GENERATIONS.values()), "every pinned generation"
    result = _published(world, ID)
    assert result["estado"] == "completa" and result["modo"] == "completa"
    assert result["copia"]["nombre"] == HOT, "root says which copy it was, not kbot_restore"
    assert result["copia"]["sha256_manifiesto"] == sha256(world.manifests[HOT].encode())
    assert result["identidad"] == IDENTITY
    assert result["admision"]["modo"] == "completa"
    assert pedidos.state(world.server.paths, ID)["estado"] == "completa"
    assert _left_plain(world, ID) == [], "R4: nothing plain after the confirmation"
    assert not (world.server.paths.uploads / ID).exists()


@pytest.mark.parametrize("changed", [HOT, GLOBALS, "dia-2026-11-22"])
def test_a_dump_with_one_bit_changed_is_refused_before_anything_runs(
    world: World, changed: str
) -> None:
    world.upload(ID, changed=changed)
    runner = FakeRunner(world)
    assert orchestrator.handle(world.server, runner, ID) == "rechazada"
    assert runner.restored == [], "R1: nothing reaches the restore"
    result = _published(world, ID)
    assert result["error"]["paso"] == "autenticacion"
    assert "plain dump is not the registered one" in result["error"]["mensaje"]
    assert _left_plain(world, ID) == []


def test_a_day_copy_that_the_hot_copy_does_not_pin_is_refused(world: World) -> None:
    # A copy of a day of the register, but another one than the hot copy pins (E4C4-01).
    world._copy(world.server.backups, "dia-2026-11-23", "dia_sellado", dia="2026-11-23")
    world.upload(ID, days=("2026-11-22", "2026-11-23"))
    runner = FakeRunner(world)
    assert orchestrator.handle(world.server, runner, ID) == "rechazada"
    assert "does not pin it" in _published(world, ID)["error"]["mensaje"]
    assert runner.restored == []


def test_a_manifest_that_the_register_does_not_vouch_for_is_refused(world: World) -> None:
    world.manifests[HOT] = world.manifests[HOT].replace(
        "2026-12-04T09:00:01", "2026-12-04T09:00:02"
    )
    world.upload(ID)
    runner = FakeRunner(world)
    assert orchestrator.handle(world.server, runner, ID) == "rechazada"
    assert "no entry of the register" in _published(world, ID)["error"]["mensaje"]


@pytest.mark.parametrize(
    "case",
    ["unknown copy", "a path out of its directory", "a file the request does not list", "no json"],
)
def test_a_request_that_does_not_validate_is_taken_as_refused(world: World, case: str) -> None:
    if case == "unknown copy":
        world.upload(ID, request={"formato": "kbot-pedido-1", "id": ID, "caliente": "otra"})
    elif case == "a path out of its directory":
        directory = world.upload(ID, publish=False)
        request = json.loads((directory / "pedido.json").read_text(encoding="utf-8"))
        request["archivos"]["../../restore/pedidos/x.volcado"] = "0" * 64
        (directory / "pedido.json").write_text(json.dumps(request), encoding="utf-8")
        directory.rename(world.server.paths.uploads / ID)
    elif case == "a file the request does not list":
        world.upload(ID, extra="otro.volcado")
    else:
        directory = world.upload(ID, publish=False)
        (directory / "pedido.json").write_bytes(b"\xff not json")
        directory.rename(world.server.paths.uploads / ID)
    runner = FakeRunner(world)
    assert orchestrator.handle(world.server, runner, ID) == "rechazada"
    assert runner.restored == []
    assert pedidos.pending(world.server.paths) == [], "it does not trigger the unit again"
    assert _left_plain(world, ID) == []


@pytest.mark.skipif(sys.platform == "win32", reason="links are refused on the Linux server")
def test_a_link_in_the_request_is_refused(world: World) -> None:
    directory = world.upload(ID, publish=False)
    target = directory / f"{HOT}.volcado"
    target.unlink()
    target.symlink_to(world.server.backups / HOT / "volcado.age")
    directory.rename(world.server.paths.uploads / ID)
    runner = FakeRunner(world)
    assert orchestrator.handle(world.server, runner, ID) == "rechazada"
    assert "not a regular file" in _published(world, ID)["error"]["mensaje"]


def test_the_admission_chooses_complete_then_sample_then_nothing() -> None:
    found = estimate(dumps=10, parquet={"a": 100, "b": 50, "c": 1}, loaded=["a", "b"])
    assert found == Estimate(preparacion=151, completa=12 * 150 + 15 * 10, muestra=12 * 150 + 150)
    many = {str(n): 10 for n in range(10)}
    sample = estimate(dumps=0, parquet=many, loaded=list(many))
    assert sample.muestra == 12 * 10 * 6 and sample.completa == 12 * 10 * 10
    assert found.muestra == found.completa, "two days of Parquet: a sample loads both"
    assert sample.preparacion == 100
    assert admit(100 + 1200, sample, margin=0) == "completa"
    assert admit(100 + 1199, sample, margin=0) == "muestra"
    assert admit(100 + 720, sample, margin=0) == "muestra"
    assert admit(100 + 719, sample, margin=0) is None
    assert admit(100 + 720 + 5, sample, margin=5) == "muestra"


def test_without_space_for_a_complete_restore_it_goes_by_sample_and_ends_partial(
    world: World,
) -> None:
    world.upload(ID)
    runner = FakeRunner(world)
    found = _estimate_of(world)
    world.free_bytes = world.server.margin + found.preparacion + found.muestra
    assert orchestrator.handle(world.server, runner, ID) == "parcial"
    assert runner.plans[0]["muestra"] is True
    assert _published(world, ID)["admision"]["modo"] == "muestra"


def test_a_sample_is_never_complete_whatever_the_restorer_says(world: World) -> None:
    world.upload(ID)
    found = _estimate_of(world)
    world.free_bytes = world.server.margin + found.preparacion + found.muestra
    runner = FakeRunner(world, claim="completa")
    assert orchestrator.handle(world.server, runner, ID) == "fallida"
    assert "by sample" in _published(world, ID)["error"]["mensaje"]


@pytest.mark.parametrize("lie", ["a day not loaded", "a step that failed", "no steps"])
def test_root_takes_no_completa_without_every_day_loaded_and_every_step(
    world: World, lie: str
) -> None:
    world.upload(ID)

    class Lying(FakeRunner):
        def restore(self, request_id: str) -> int:
            code = super().restore(request_id)
            path = self.world.server.paths.isolated / f"{request_id}.json"
            result = json.loads(path.read_text(encoding="utf-8"))
            if lie == "a day not loaded":
                result["dias"]["2026-11-22"]["estado"] = "sin_comprobar"
            elif lie == "a step that failed":
                result["pasos"][5]["estado"] = "fallido"
            else:
                del result["pasos"]
            path.write_text(json.dumps(result), encoding="utf-8")
            return code

    assert orchestrator.handle(world.server, Lying(world), ID) == "fallida"
    assert "without every day loaded" in _published(world, ID)["error"]["mensaje"]


def test_without_space_even_for_a_sample_nothing_is_prepared(world: World) -> None:
    world.upload(ID)
    world.free_bytes = world.server.margin  # less than any estimate on top of the margin
    runner = FakeRunner(world)
    assert orchestrator.handle(world.server, runner, ID) == "fallida"
    error = _published(world, ID)["error"]
    assert error["paso"] == "admision" and error["espacio"] is True
    assert runner.restored == []
    assert not list(world.server.paths.inputs.iterdir()), "nothing written on the volume"


def test_the_floor_reached_during_the_preparation_aborts_and_removes_what_it_wrote(
    world: World,
) -> None:
    world.upload(ID)
    world.fills = True  # admitted, and the disk fills with the first copy on the volume
    runner = FakeRunner(world)
    assert orchestrator.handle(world.server, runner, ID) == "fallida"
    error = _published(world, ID)["error"]
    assert error["paso"] == "preparacion" and error["espacio"] is True
    assert runner.restored == []
    assert _left_plain(world, ID) == []


def test_a_restore_unit_without_a_result_fails(world: World) -> None:
    world.upload(ID)
    runner = FakeRunner(world, no_result=True)
    assert orchestrator.handle(world.server, runner, ID) == "fallida"
    assert "left no result" in _published(world, ID)["error"]["mensaje"]
    assert _left_plain(world, ID) == [], "its cluster goes too"


@pytest.mark.skipif(sys.platform == "win32", reason="links are refused on the Linux server")
def test_a_result_of_the_restorer_that_is_a_link_is_not_read(world: World) -> None:
    world.upload(ID)

    class Linking(FakeRunner):
        def restore(self, request_id: str) -> int:
            fake = self.world.root / "falso.json"
            fake.write_text(json.dumps({"estado": "completa"}), encoding="utf-8")
            (self.world.server.paths.isolated / f"{request_id}.json").symlink_to(fake)
            return 0

    assert orchestrator.handle(world.server, Linking(world), ID) == "fallida"


def test_the_total_time_counts_the_wait_in_the_queue(world: World) -> None:
    """E4C4-07: a request published 100 minutes before it was taken, by a PC that started
    10 minutes before that."""
    now = datetime.now(UTC)
    started = now - timedelta(minutes=110)
    directory = world.upload(ID, times={"inicio": started.isoformat(), "subido": "x"})
    published = (now - timedelta(minutes=100)).timestamp()
    os.utime(directory / "pedido.json", (published, published))
    assert orchestrator.handle(world.server, FakeRunner(world), ID) == "completa"
    times = _published(world, ID)["tiempos"]
    assert times["espera_segundos"] >= 100 * 60
    assert times["total_segundos"] >= 110 * 60 and times["total_desde"] == "pc"
    assert times["pc"] == {"inicio": started.isoformat(), "subido": "x"}
    assert {"preparacion_segundos", "restauracion_segundos", "confirmado"} <= set(times)


def test_an_identifier_already_seen_is_removed_without_running_again(world: World) -> None:
    world.upload(ID)
    runner = FakeRunner(world)
    orchestrator.handle(world.server, runner, ID)
    before = pedidos.state(world.server.paths, ID)
    world.upload(ID)
    assert "already seen" in orchestrator.handle(world.server, runner, ID)
    assert runner.restored == [ID], "R6: each request once"
    assert pedidos.state(world.server.paths, ID) == before
    assert pedidos.pending(world.server.paths) == []


def test_a_cut_in_the_middle_ends_cut_and_clean_at_the_next_recovery(world: World) -> None:
    world.upload(ID)
    paths = world.server.paths
    pedidos.take(paths, ID)
    pedidos.set_state(paths, ID, "restaurando")
    (paths.inputs / ID).mkdir()
    (paths.inputs / ID / "x.parquet").write_bytes(b"p")
    (paths.isolated / "cluster").mkdir()
    runner = FakeRunner(world)
    done = orchestrator.recover(world.server, runner)
    assert runner.orphans_stopped == 1
    assert f"{ID}: cortada" in done
    assert _published(world, ID)["estado"] == "cortada"
    assert _left_plain(world, ID) == []


def test_the_check_of_the_rehearsal_never_reads_a_result_not_yet_confirmed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E4C4-13, for the rehearsal: a cut between its result and its terminal state leaves the
    result private; the check sees no rehearsal, and after the recovery, a cut one."""
    paths = world.server.paths
    rehearsal = "ensayo-20261205T040500Z"
    pedidos.set_state(paths, rehearsal, "restaurando", tipo="ensayo")
    real = pedidos.set_state

    class Down(BaseException):
        pass

    def cut(paths_: pedidos.Paths, request_id: str, estado: str, **extra: object) -> object:
        if extra.get("confirmado"):
            raise Down
        return real(paths_, request_id, estado, **extra)

    monkeypatch.setattr(pedidos, "set_state", cut)
    with pytest.raises(Down):
        pedidos.confirm(paths, rehearsal, {"estado": "parcial", "id": rehearsal})
    monkeypatch.setattr(pedidos, "set_state", real)
    now = datetime(2026, 12, 6, tzinfo=UTC)
    assert orchestrator.last_rehearsal(world.server, now) == ["no rehearsal has run yet"]
    orchestrator.recover(world.server, FakeRunner(world))
    assert "ended cortada" in orchestrator.last_rehearsal(world.server, now)[0]


def _estimate_of(world: World) -> Estimate:
    """What the admission estimates for the default request of ``world``: the days of 2026-11-21
    and 2026-11-22 from their day copies, the other nine from their Parquet."""
    sizes = orchestrator._parquet_sizes(world.server, json.loads(world.manifests[HOT]))
    dumps = sum(len(world.plain[n]) for n in (HOT, GLOBALS, "dia-2026-11-21", "dia-2026-11-22"))
    found = estimate(dumps, sizes, [GENERATIONS[d] for d in GENERATED[:-1]])
    assert found.muestra < found.completa
    return found


@needs_flock
def test_two_requests_are_served_one_after_the_other_once_each(world: World) -> None:
    world.upload(OTHER)
    world.upload(ID)
    runner = FakeRunner(world)
    done = orchestrator.serve(world.server, runner)
    assert runner.restored == [ID, OTHER], "in the order of their identifiers"
    assert f"{ID}: completa" in done and f"{OTHER}: completa" in done
    orchestrator.serve(world.server, runner)
    assert runner.restored == [ID, OTHER], "R6: once each"


@needs_flock
def test_the_cleaning_does_nothing_while_a_run_holds_the_lock(world: World) -> None:
    paths = world.server.paths
    pedidos.set_state(paths, ID, "restaurando", tipo="integral")
    with orchestrator.locked(paths.lock, wait=True):
        assert orchestrator.clean_up(world.server, FakeRunner(world)) == [
            "a run holds the lock: it cleans after itself"
        ]
    assert pedidos.state(paths, ID)["estado"] == "restaurando"
    assert f"{ID}: cortada" in orchestrator.clean_up(world.server, FakeRunner(world))


@needs_flock
def test_the_rehearsal_restores_by_sample_with_test_keys_and_leaves_nothing(world: World) -> None:
    runner = FakeRunner(world)
    result = orchestrator.rehearse(world.server, runner)
    assert result["estado"] == "parcial" and result["tipo"] == "ensayo"
    plan = runner.plans[0]
    assert plan["muestra"] is True and plan["globales"] is None
    assert sorted(plan["copias_de_dia"]) == ["2026-11-21"], "its own day copy only"
    assert sorted(plan["parquet"]) == sorted(GENERATIONS.values())
    assert result["identidad"] == "age1" + "p" * 58
    assert list(world.server.keys.iterdir()) == [], "the test keys go"
    assert list(world.server.rehearsal.iterdir()) == [], "and the copies of the rehearsal"
    assert _left_plain(world, result["id"]) == []
    assert not (world.server.paths.published / f"{result['id']}.json").exists()
    assert orchestrator.last_rehearsal(world.server) == []
    late = datetime.now(UTC) + timedelta(days=36)
    assert "older than 35 days" in orchestrator.last_rehearsal(world.server, late)[0]


def test_an_installation_only_takes_the_rehearsal_that_it_asked_for(world: World) -> None:
    """F5K2-14: one of before the migration, or of a copy of another base, ended well too."""
    now = datetime(2027, 1, 15, 12, tzinfo=UTC)
    results = world.server.paths.results
    results.mkdir(parents=True, exist_ok=True)

    def said(at: str, copy: str, head: object) -> list[str]:
        for path in results.glob("ensayo-*.json"):
            path.unlink()
        copied = {"nombre": f"ensayo-20270115T{copy}Z", "cabeza": head}
        (results / f"ensayo-20270115T{at}Z.json").write_text(
            json.dumps({"estado": "parcial", "copia": copied}), encoding="utf-8"
        )
        assert orchestrator.last_rehearsal(world.server, now) == []
        since = datetime(2027, 1, 15, 11, tzinfo=UTC)
        return orchestrator.last_rehearsal(world.server, now, since=since, head="0013")

    assert said("110000", "110001", ["0013"]) == []
    for name, *given in (
        ("the rehearsal of before", "105959", "110001", ["0013"]),
        ("the copy of before", "110000", "105959", ["0013"]),
        ("another head", "110000", "110001", ["0011"]),
        ("two heads", "110000", "110001", ["0013", "0011"]),
        ("without its head", "110000", "110001", None),
    ):
        assert len(said(*given)) == 1, name


@needs_flock
def test_a_failed_rehearsal_is_reported(world: World) -> None:
    assert orchestrator.last_rehearsal(world.server) == ["no rehearsal has run yet"]
    world.free_bytes = 0
    result = orchestrator.rehearse(world.server, FakeRunner(world))
    assert result["estado"] == "fallida"
    assert "ended fallida" in orchestrator.last_rehearsal(world.server)[0]
