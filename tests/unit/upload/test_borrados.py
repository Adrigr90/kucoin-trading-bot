"""The deletion of a sealed-day copy of the bucket with the authorization of the base
(02 §13.1, point 4, «E4c-4b», point 7): the refusals of the base, an intention finished by
the next runs with a DELETE conditioned on the ETag, the admission, and a base that does
not answer."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from kbot.upload import service
from kbot.upload import state as upload_state
from kbot.upload.store import Transient
from tests.unit.upload.support import START, hot_name, publish
from tests.unit.upload.test_service import Setup, relying_on

D = date(2026, 11, 27)
S = "dia-2026-11-27"
DUMP, MANIFEST = service.objects_of(S)
CLASS_2 = [{"dia": D.isoformat(), "copia_de_dia": None, "generacion": "G1"}]


def eligible(tmp_path: Path) -> Setup:
    """S verified in the bucket; for the base, D eligible and G1 of D, current."""
    s = Setup(tmp_path)
    s.deletions.eligible = {D}
    s.deletions.current = {"G1": D}
    publish(s.backups, S, b"day")
    assert s.run().errors == []
    return s


def hot(
    s: Setup,
    hours: float,
    number: int,
    *,
    left_out: list[dict[str, Any]] | None = None,
    knows_eligible: bool = True,
) -> str:
    """A hot copy published by kbot-backup ``hours`` after START, with its number; by
    default it leaves D out by class 2 with G1. The clock goes to it."""
    moment = START + timedelta(hours=hours)
    name = hot_name(moment)
    knowledge = {
        "dias_elegibles": [D.isoformat()] if knows_eligible else [],
        "generaciones_vigentes": ["G1"] if knows_eligible else [],
    }
    publish(
        s.backups,
        name,
        name.encode(),
        archivo=knowledge,
        numero_copia=number,
        dias_excluidos=CLASS_2 if left_out is None else left_out,
    )
    s.clock.now = moment
    return name


def in_bucket(s: Setup, name: str) -> bool:
    return name in s.storage.current_names()


def authorizations(s: Setup) -> list[tuple[Any, ...]]:
    return [argument for operation, argument in s.deletions.calls if operation == "authorize"]


def test_the_base_refuses_while_a_copy_runs_or_after_a_publication_not_seen(
    tmp_path: Path,
) -> None:
    s = eligible(tmp_path)
    s.deletions.in_progress = True  # a hot copy en_curso
    hot(s, 1, 5)
    assert s.run().errors == []
    assert in_bucket(s, DUMP) and S in s.state()["verificadas"]  # type: ignore[operator]
    s.deletions.in_progress = False
    s.deletions.last_published = 6  # published, and not yet in the register
    s.clock.advance(hours=1)
    assert s.run().errors == []
    assert in_bucket(s, DUMP)
    # The next copy enters the register: the greatest number examined is 6, from a copy
    # that is only local (00:55 + 3 h is out of the cadence of 6 h).
    hot(s, 3, 6)
    report = s.run(hot_every_hours=6)
    assert report.errors == [] and report.deleted == [S]
    assert [a[4] for a in authorizations(s)] == [5, 5, 6]
    day, objects, identities, generations, _ = authorizations(s)[-1]
    assert (day, objects, generations) == (D, [DUMP, MANIFEST], ["G1"])
    assert not in_bucket(s, DUMP) and not in_bucket(s, MANIFEST)
    # Each DELETE went with the ETag of the last listing, the manifest first.
    assert s.storage.sent("DeleteObject")[-2:] == [MANIFEST, DUMP]
    assert [s.storage.objects[n][-2].version_id for n in (DUMP, MANIFEST)] == [
        identity.removeprefix("etag-") for identity in identities
    ]


def test_a_copy_that_fixes_s_without_a_generation_keeps_it_and_the_base_is_not_asked(
    tmp_path: Path,
) -> None:
    s = eligible(tmp_path)
    fixing = relying_on(s, S)  # class 1, without a generation of D
    hot(s, 1, 5, left_out=[fixing])
    hot(s, 2, 6)  # the newest leaves D out by class 2
    assert s.run(hot_every_hours=1).errors == []
    assert in_bucket(s, DUMP) and authorizations(s) == []


def test_an_intention_is_finished_by_the_next_runs_and_never_reaches_other_bytes(
    tmp_path: Path,
) -> None:
    s = eligible(tmp_path)
    s.storage.fail["DeleteObject"] = [Transient("lost")] * 3  # every attempt
    hot(s, 1, 5)
    report = s.run()
    assert any(e.startswith("Transient") for e in report.errors)
    [intention] = s.deletions.intentions
    # From the intention on, S counts as deleted: no longer verified, never uploaded again.
    assert S not in s.state()["verificadas"]  # type: ignore[operator]
    assert in_bucket(s, DUMP) and in_bucket(s, MANIFEST)
    # Someone puts other bytes under the name of the dump before the next run.
    s.storage.tamper(DUMP, b"other bytes")
    s.clock.advance(hours=1)
    assert s.run().errors == []
    assert not in_bucket(s, MANIFEST)
    assert s.storage.bytes_of(DUMP) == b"other bytes"  # the ETag kept them out of reach
    assert s.deletions.ends == {}  # the next listing decides
    s.clock.advance(hours=1)
    assert s.run().errors == []
    assert s.deletions.ends == {intention["id"]: "borrada"}
    assert s.storage.sent("PutObject").count(DUMP) == 1
    assert s.storage.sent("PutObject").count(MANIFEST) == 1


def test_an_intention_whose_objects_never_were_there_ends_as_no_existia(tmp_path: Path) -> None:
    s = eligible(tmp_path)
    s.deletions.intentions.append(
        {
            "id": 1,
            "day": date(2026, 11, 20),
            "objects": ["dia/dia-2026-11-20/volcado.age", "dia/dia-2026-11-20/manifiesto.json"],
            "identities": ["etag-x", "etag-y"],
            "generations": ["G0"],
            "last_run": 1,
        }
    )
    s.clock.advance(hours=1)
    assert s.run().errors == []
    assert s.deletions.ends == {1: "no_existia"}
    assert s.storage.sent("DeleteObject") == []


def test_a_copy_that_fixes_a_condemned_day_copy_is_never_admitted(tmp_path: Path) -> None:
    s = eligible(tmp_path)
    fixing = relying_on(s, S)
    hot(s, 1, 5)
    assert s.run().deleted == [S]
    # Two copies published before the intention reached them, and still waiting: K fixes S
    # by class 1, J is older and clean.
    j = hot(s, 1.5, 6)
    k = hot(s, 2, 7, left_out=[fixing])
    report = s.run()
    assert report.not_admitted == [k] and report.errors == []
    assert s.state()["no_admitidas"] == [k]
    assert not any(k in name or j in name for name in s.storage.sent("PutObject"))
    # J, older than the refused K, is never uploaded in its place; the next copy is.
    s.clock.advance(hours=0.5)
    assert s.run().uploaded == []
    later = hot(s, 3, 8)
    assert s.run().uploaded == [later]


def test_a_name_with_an_intention_is_never_uploaded_again_even_with_the_state_lost(
    tmp_path: Path,
) -> None:
    s = eligible(tmp_path)
    hot(s, 1, 5)
    assert s.run().deleted == [S]
    # The external copy of G1 is revoked: the next hot copies carry D whole, and nothing
    # in them says that D is eligible. The state forgets the names it learned.
    hot(s, 2, 6, left_out=[], knows_eligible=False)
    path = s.uploads / upload_state.STATE
    value = json.loads(path.read_text(encoding="utf-8"))
    del value["con_intencion"]
    path.write_text(json.dumps(value), encoding="utf-8")
    report = s.run()
    assert report.errors == []
    assert s.storage.sent("PutObject").count(DUMP) == 1
    assert {DUMP, MANIFEST} <= set(s.state()["con_intencion"])  # type: ignore[arg-type]
    s.clock.advance(hours=1)
    s.run()
    assert s.storage.sent("PutObject").count(DUMP) == 1


def test_without_an_answer_of_the_base_nothing_is_deleted_and_nothing_is_admitted(
    tmp_path: Path,
) -> None:
    s = eligible(tmp_path)
    fixing = relying_on(s, S)
    s.deletions.down = {"pending"}
    first = hot(s, 1, 5)
    report = s.run()
    assert report.errors == [
        "the pending deletions could not be read: pending: the base did not answer"
    ]
    assert report.uploaded == [first] and in_bucket(s, DUMP)
    s.deletions.down = {"authorize"}
    s.clock.advance(hours=1)
    report = s.run()
    assert any("did not answer for its deletion" in e for e in report.errors)
    assert in_bucket(s, DUMP) and s.deletions.intentions == []
    s.deletions.down = {"has_intent"}
    globals_copy = publish(s.globals_dir, "globales-20261201T034000Z", b"roles")
    waiting = hot(s, 3, 6, left_out=[fixing])  # it has to ask about S
    report = s.run()
    assert report.uploaded == [globals_copy.path.name]
    assert any(e.startswith(f"{waiting}: the base did not say") for e in report.errors)
    assert waiting not in s.state().get("no_admitidas", [])  # type: ignore[operator]
    s.deletions.down = set()
    s.clock.advance(hours=1)
    assert waiting in s.run().uploaded
