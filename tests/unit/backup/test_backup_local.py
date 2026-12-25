"""The local backups (02 §13.1, point 4; stage E4c-1): what needs no database."""

from __future__ import annotations

import errno
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from hypothesis import given
from hypothesis import strategies as st

from kbot.archive.canonical import json_text
from kbot.backup import local
from kbot.core.jcs import MAX_SAFE_INTEGER
from tests.unit.upload.support import START, FakeDeletions, hot_name, publish

PRINCIPAL = "age1qtkaygfztawje3lye07w82gd0m2vqc6z5ymfpqnszpj04x4d296qsp2vfv"
RECOVERY = "age1pwcwfacsagfjpqydkcxpc6lzzzed7fhqsjxdj6unzv0t3q3pwazqeql06x"


def copies(directory: Path, *names: str) -> None:
    for name in names:
        (directory / name).mkdir()
        (directory / name / local.DUMP).write_bytes(b"x")


def test_the_local_retention_keeps_three_hourly_copies_and_the_last_daily_one(
    tmp_path: Path,
) -> None:
    names = [
        "caliente-20261117T104000Z",
        "caliente-20261117T114000Z",
        "caliente-20261118T004000Z",  # the first of the last day: the daily copy
        "caliente-20261118T014000Z",
        "caliente-20261118T024000Z",
        "caliente-20261118T034000Z",
    ]
    assert local.hot_to_delete(names) == names[:2]
    assert local.hot_to_delete(list(reversed(names))) == names[:2]  # names sort by time
    assert local.hot_to_delete(names[:2]) == []
    assert local.hot_to_delete([]) == []
    copies(tmp_path, *names)
    deleted = local.retention(tmp_path)
    assert sorted(p.name for p in deleted) == names[:2]
    assert sorted(p.name for p in tmp_path.iterdir()) == names[2:]


D20 = date(2026, 11, 20)
CLASS_2 = [{"dia": "2026-11-20", "copia_de_dia": None, "generacion": "G1"}]


def local_day_copies(tmp_path: Path) -> FakeDeletions:
    """Two local day copies and a hot copy, number 4, that leaves the 20th out by class 2;
    for the base, the 20th is eligible and G1 of it, current."""
    publish(tmp_path, "dia-2026-11-20", b"day 20")
    publish(tmp_path, "dia-2026-11-21", b"day 21")
    publish(tmp_path, hot_name(START), b"hot", numero_copia=4, dias_excluidos=CLASS_2)
    return FakeDeletions(eligible={D20}, current={"G1": D20})


def test_a_local_day_copy_goes_only_with_an_intention_of_its_own_bytes(tmp_path: Path) -> None:
    """«E4c-4b», point 7, destination servidor: the hot retention alone deletes no day copy,
    and a day copy goes only for a day eligible with its external copy current, with the
    intention the base authorizes, which keeps the SHA-256 of each file."""
    deletions = local_day_copies(tmp_path)
    assert local.retention(tmp_path) == []
    assert local.day_copies_retention(tmp_path, deletions, set(), {"G1"}) == []
    assert local.day_copies_retention(tmp_path, deletions, {D20}, {"G2"}) == []
    assert deletions.calls == [("pending", None), ("pending", None)]  # the base decides nothing
    identities = [local.sha256_file(tmp_path / o) for o in local.server_objects("dia-2026-11-20")]
    deleted = local.day_copies_retention(tmp_path, deletions, {D20}, {"G1"})
    assert [p.name for p in deleted] == ["dia-2026-11-20"]
    [intention] = deletions.intentions
    assert intention["objects"] == ["dia-2026-11-20/volcado.age", "dia-2026-11-20/manifiesto.json"]
    assert intention["identities"] == identities
    assert (intention["generations"], intention["last_run"]) == (["G1"], 4)
    assert deletions.ends == {1: "borrada"}
    assert not (tmp_path / "dia-2026-11-20").exists() and (tmp_path / "dia-2026-11-21").is_dir()


def test_a_refused_authorization_deletes_nothing(tmp_path: Path) -> None:
    deletions = local_day_copies(tmp_path)
    deletions.in_progress = True
    assert local.day_copies_retention(tmp_path, deletions, {D20}, {"G1"}) == []
    deletions.in_progress = False
    deletions.last_published = 5  # a copy published that the register does not have yet
    assert local.day_copies_retention(tmp_path, deletions, {D20}, {"G1"}) == []
    assert (tmp_path / "dia-2026-11-20" / local.DUMP).is_file()


def test_a_pending_intention_never_deletes_other_bytes_and_ends(tmp_path: Path) -> None:
    """An intention left without an end (the process fell after it): the next run deletes
    each file that still has its SHA-256, never other bytes with the same name."""
    deletions = local_day_copies(tmp_path)
    objects = local.server_objects("dia-2026-11-20")
    identities = [local.sha256_file(tmp_path / o) for o in objects]
    assert deletions.authorize(D20, objects, identities, ["G1"], 4) == 1
    (tmp_path / objects[0]).write_bytes(b"other bytes")  # the dump, rewritten
    assert local.day_copies_retention(tmp_path, deletions, set(), set()) != []
    assert (tmp_path / objects[0]).read_bytes() == b"other bytes"
    assert not (tmp_path / objects[1]).exists()
    assert deletions.ends == {1: "borrada"}


def test_a_pending_intention_whose_files_are_gone_ends_as_no_existia(tmp_path: Path) -> None:
    deletions = local_day_copies(tmp_path)
    objects = local.server_objects("dia-2026-11-19")
    assert deletions.authorize(date(2026, 11, 19), objects, ["a" * 64, "b" * 64], ["G0"], 4) is None
    deletions.current["G0"] = date(2026, 11, 19)
    deletions.eligible.add(date(2026, 11, 19))
    assert deletions.authorize(date(2026, 11, 19), objects, ["a" * 64, "b" * 64], ["G0"], 4) == 1
    assert local.day_copies_retention(tmp_path, deletions, set(), set()) == []
    assert deletions.ends == {1: "no_existia"}


@pytest.mark.parametrize("changed", [0, 1, 2])
def test_a_new_intention_ends_with_what_this_run_deleted(tmp_path: Path, changed: int) -> None:
    """E4C4-35: files rewritten between the authorization and the deletion stay, and the
    end and the report say what really went: ``borrada`` only if some file of it went."""
    deletions = local_day_copies(tmp_path)
    objects = local.server_objects("dia-2026-11-20")
    authorize = deletions.authorize

    def authorize_then_rewrite(*args: Any) -> int | None:
        intention = authorize(*args)
        for relative in objects[:changed]:
            (tmp_path / relative).write_bytes(b"other bytes")
        return intention

    deletions.authorize = authorize_then_rewrite  # type: ignore[method-assign]
    deleted = local.day_copies_retention(tmp_path, deletions, {D20}, {"G1"})
    assert deletions.ends == {1: "no_existia" if changed == 2 else "borrada"}
    assert [p.name for p in deleted] == ([] if changed == 2 else ["dia-2026-11-20"])
    for relative in objects[:changed]:
        assert (tmp_path / relative).read_bytes() == b"other bytes"
    for relative in objects[changed:]:
        assert not (tmp_path / relative).exists()


def test_an_intention_whose_end_was_lost_ends_in_the_next_run(tmp_path: Path) -> None:
    """The files went, and the base did not answer for the end: the next run finds them
    gone, records ``no_existia`` and reports nothing deleted."""
    deletions = local_day_copies(tmp_path)
    deletions.down = {"end"}
    with pytest.raises(psycopg.OperationalError):
        local.day_copies_retention(tmp_path, deletions, {D20}, {"G1"})
    assert not (tmp_path / "dia-2026-11-20").exists() and deletions.ends == {}
    deletions.down = set()
    assert local.day_copies_retention(tmp_path, deletions, {D20}, {"G1"}) == []
    assert deletions.ends == {1: "no_existia"}
    assert len(deletions.intentions) == 1


def test_an_object_outside_the_day_copies_is_refused(tmp_path: Path) -> None:
    deletions = local_day_copies(tmp_path)
    deletions.intentions.append(
        {
            "id": 9,
            "day": D20,
            "objects": ["../etc/x", "dia-2026-11-20/volcado.age"],
            "identities": ["a", "b"],
            "generations": ["G1"],
            "last_run": 4,
        }
    )
    with pytest.raises(local.BackupError, match="not an object of a local day copy"):
        local.day_copies_retention(tmp_path, deletions, set(), set())


def test_the_weekly_global_objects_keep_the_last_two(tmp_path: Path) -> None:
    names = [f"globales-202611{d}T034000Z" for d in ("08", "15", "22")]
    copies(tmp_path, *names)
    assert [p.name for p in local.globals_retention(tmp_path)] == names[:1]
    assert sorted(p.name for p in tmp_path.iterdir()) == names[1:]


def test_the_attempts_of_a_stopped_run_are_removed_and_nothing_else(tmp_path: Path) -> None:
    copies(tmp_path, ".caliente-20261117T104000Z.tmp", "caliente-20261117T114000Z")
    (tmp_path / local.REGISTER).write_text("{}\n", encoding="utf-8")
    removed = local.remove_attempts(tmp_path)
    assert [p.name for p in removed] == [".caliente-20261117T104000Z.tmp"]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "caliente-20261117T114000Z",
        local.REGISTER,
    ]


def test_the_recipients_are_the_two_public_keys_and_never_a_private_one(tmp_path: Path) -> None:
    file = tmp_path / "age-recipients.txt"
    file.write_text(f"# principal\n{PRINCIPAL}\n# recovery\n{RECOVERY}\n", encoding="utf-8")
    assert local.recipients(file) == [PRINCIPAL, RECOVERY]
    file.write_text(f"{PRINCIPAL}\n", encoding="utf-8")
    with pytest.raises(local.BackupError, match="principal and the recovery"):
        local.recipients(file)
    file.write_text(f"{PRINCIPAL}\n{RECOVERY}\nAGE-SECRET-KEY-1QQQ\n", encoding="utf-8")
    with pytest.raises(local.BackupError, match="private key"):
        local.recipients(file)
    # The file of the repository is the one the server installs.
    repository = Path(__file__).resolve().parents[3] / "deploy" / "etc" / "kbot"
    assert local.recipients(repository / "age-recipients.txt") == [PRINCIPAL, RECOVERY]


def finished(directory: Path, name: str, content: bytes = b"cipher", **extra: Any) -> local.Copy:
    """A copy taken through the real protocol of the module: attempt, then finish."""
    with local._attempt(directory, name) as (temporary, final):
        (temporary / local.DUMP).write_bytes(content)
        manifest: dict[str, Any] = {
            "nombre": name,
            "clase": "caliente",
            "creada": "2026-11-18T10:40:00+00:00",
            "volcado": {
                "sha256_claro": "a" * 64,
                "sha256_cifrado": local.sha256_file(temporary / local.DUMP),
            },
            **extra,
        }
        return local._finish(directory, temporary, final, manifest)


def test_a_copy_is_registered_before_it_is_published(tmp_path: Path) -> None:
    """Review of E4c-1, E4c1-04: a published copy always has its register entry."""
    copy = finished(tmp_path, "caliente-20261118T104000Z")
    entries = local.register_entries(tmp_path)
    assert [e["copia"] for e in entries] == [copy.path.name]
    assert [c.path for c in local.published(tmp_path, local.HOT_PREFIX)] == [copy.path]
    assert local.reconcile(tmp_path) == []


def test_a_register_that_fails_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_disk(*_: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(local, "_register", full_disk)
    with pytest.raises(OSError, match="No space"):
        finished(tmp_path, "dia-2026-11-20")
    assert list(tmp_path.iterdir()) == []  # neither the copy nor its attempt


def test_a_rename_that_fails_leaves_only_an_entry_that_authenticates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(self: Path, target: Path) -> Path:
        raise OSError(errno.EIO, "rename failed")

    monkeypatch.setattr(Path, "rename", refused)
    with pytest.raises(OSError, match="rename failed"):
        finished(tmp_path, "dia-2026-11-20")
    monkeypatch.undo()
    assert sorted(p.name for p in tmp_path.iterdir()) == [local.REGISTER]
    assert local.published(tmp_path, local.DAY_PREFIX) == []
    # The day is still pending, and the next copy of it is published normally.
    copy = finished(tmp_path, "dia-2026-11-20")
    assert [c.path for c in local.published(tmp_path, local.DAY_PREFIX)] == [copy.path]


def test_a_published_copy_without_its_entry_is_removed_and_goes_back_to_pending(
    tmp_path: Path,
) -> None:
    kept = finished(tmp_path, "dia-2026-11-20")
    lost = finished(tmp_path, "dia-2026-11-21", content=b"other")
    register = tmp_path / local.REGISTER
    lines = register.read_text(encoding="utf-8").splitlines()
    register.write_text(lines[0] + "\n", encoding="utf-8")  # the entry of 21 Nov is lost
    assert local.reconcile(tmp_path) == [lost.path]
    assert [c.path for c in local.published(tmp_path, local.DAY_PREFIX)] == [kept.path]
    # A manifest that no longer matches its entry is not vouched for either.
    manifest = json.loads((kept.path / local.MANIFEST).read_text(encoding="utf-8"))
    manifest["volcado"]["sha256_claro"] = "b" * 64
    (kept.path / local.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    assert local.reconcile(tmp_path) == [kept.path]


def test_a_line_cut_by_a_full_disk_never_breaks_the_register(tmp_path: Path) -> None:
    first = finished(tmp_path, "caliente-20261118T104000Z")
    with (tmp_path / local.REGISTER).open("a", encoding="utf-8") as handle:
        handle.write('{"copia": "caliente-2026')  # what a full disk can leave
    second = finished(tmp_path, "caliente-20261118T114000Z")
    names = [e["copia"] for e in local.register_entries(tmp_path)]
    assert names == [first.path.name, second.path.name]
    assert local.reconcile(tmp_path) == []


def test_a_manifest_changed_in_one_fingerprint_is_no_longer_vouched_for(tmp_path: Path) -> None:
    """Residual of E4c1-02: the register binds the bytes of the whole manifest, so one hex
    digit changed in a fingerprint, with the rows and the dump kept, makes the copy unusable
    as a source of fingerprints; the next run removes it and makes it again."""
    partitions = [{"particion": "market.candles_p20261120", "filas": 7, "huella": "1" * 64}]
    copy = finished(tmp_path, "dia-2026-11-20", particiones=partitions)
    assert [c.path for c in local.published(tmp_path, local.DAY_PREFIX)] == [copy.path]
    text = (copy.path / local.MANIFEST).read_text(encoding="utf-8")
    altered = text.replace("1" * 64, "1" * 63 + "2")  # one hex digit; rows and dump kept
    assert altered != text
    (copy.path / local.MANIFEST).write_text(altered, encoding="utf-8", newline="\n")
    assert local.published(tmp_path, local.DAY_PREFIX) == []  # never a source of reuse
    assert local.reconcile(tmp_path) == [copy.path]
    # Made again, it is vouched for and its fingerprints can be reused normally.
    again = finished(tmp_path, "dia-2026-11-20", particiones=partitions)
    assert [c.path for c in local.published(tmp_path, local.DAY_PREFIX)] == [again.path]


# What a jsonb can hold: its numbers as their digits, of any size.
ENTEROS = st.integers(-(10**30), 10**30)
EXACTOS = st.decimals(
    allow_nan=False, allow_infinity=False, places=25, min_value=-1000, max_value=1000
)


def _valores(numeros: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    return st.recursive(
        st.none() | st.booleans() | st.text(max_size=5) | numeros,
        lambda x: st.lists(x, max_size=4) | st.dictionaries(st.text(max_size=4), x, max_size=4),
        max_leaves=12,
    )


def _escrito(value: Any) -> str:
    """The JSON of a value, with every number as its digits."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(k)}: {_escrito(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_escrito, value)) + "]"
    return json.dumps(value)


def _con_tipo(value: Any) -> Any:
    """The value with the type of each part, so that 1, true and "1" are not the same."""
    if isinstance(value, dict):
        return {k: _con_tipo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_con_tipo(v) for v in value]
    if isinstance(value, int | Decimal) and not isinstance(value, bool):
        return ("número", Decimal(value))
    return (type(value).__name__, value)


@given(_valores(ENTEROS | EXACTOS))
def test_the_text_of_a_jsonb_says_its_value_and_its_types(value: Any) -> None:
    """F5E5B-04: reading it back gives the same numbers, exact, and never a string for one. So
    two values that differ, also only in a type, never have the same text."""
    text = local._json_text(_escrito(value))
    back = json.loads(text, parse_float=Decimal, parse_int=Decimal)
    assert _con_tipo(back) == _con_tipo(value)


@given(_valores(st.integers(-MAX_SAFE_INTEGER, MAX_SAFE_INTEGER)))
def test_the_text_of_a_jsonb_that_had_one_does_not_change(value: Any) -> None:
    assert local._json_text(json.dumps(value)) == json_text(value)


@pytest.mark.parametrize("digits", [16, 17, 18, 4300, 4301, 5000, 131_072])
@pytest.mark.parametrize("sign", ["", "-"])
def test_an_integer_of_any_length_is_a_number(digits: int, sign: str) -> None:
    """The residual of F5E5B-04: a numeric has up to 131,072 digits, and Python refuses to make
    an int of a text of more than 4,300."""
    n = sign + "1" + "0" * (digits - 2) + "7"
    assert local._json_text(n) == local._json_text(n + ".0") == n
    nested = '{"a": [%s, {"b": %s}]}'
    assert local._json_text(nested % (n, n + ".00")) == f'{{"a":[{n},{{"b":{n}}}]}}'
    assert local._json_text(f'"{n}"') == f'"{n}"'


def test_a_number_that_ends_in_zeros_is_the_same_number() -> None:
    assert local._json_text('{"b": [1.50, 2.0], "a": "1.50"}') == '{"a":"1.50","b":[1.5,2]}'
