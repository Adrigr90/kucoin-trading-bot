"""AV3 (``02`` §13.3.8): what is told of each thing that is right or wrong, and when. And the facts
that are told together."""

from __future__ import annotations

import json
from datetime import timedelta
from itertools import pairwise

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.avisos import temas
from kbot.avisos.temas import Condicion, Estado, EstadoIlegible, Hecho, Vista, cuenta

from .apoyo import T0

MEDIA_HORA = timedelta(minutes=30)
DOS_LECTURAS = timedelta(seconds=50)
CLAVE = "systemd:svc-ingest-kraken.service"


def hora(at):
    return f"{at:%d %H:%M:%S}"


def de_ida_y_vuelta(estado: Estado) -> Estado:
    """As the next pass finds it: each one begins from the file."""
    return temas.leido(json.loads(json.dumps(temas.escrito(estado))))


def vista(said: str, plazo: timedelta) -> Vista | None:
    """A reading: «mal», «bien», «?» (it is in the middle of something) or «-» (no answer)."""
    bad = Condicion(CLAVE, "critica", "se ha caído", "ya funciona", plazo)
    if said == "-":
        return None
    unknown = frozenset({CLAVE}) if said == "?" else frozenset()
    return Vista("systemd", (bad,) if said == "mal" else (), unknown)


def segun_la_regla(lecturas, plazo):
    """What has to be told, by the words of §13.3.3, looking each time at the whole history. Apart
    from the code: it keeps nothing from one reading to the next but what was told."""
    told = []
    for i, (at, said) in enumerate(lecturas):
        if said not in ("mal", "bien"):
            continue  # nothing is told of what is not seen
        known = [(t, v) for t, v in lecturas[: i + 1] if v in ("mal", "bien")]
        since = at
        for t, v in reversed(known):
            if v != said:
                break
            since = t
        last = told[-1] if told else None
        last_bad = max((t for t, what in told if what == "mal"), default=None)
        open_ = last is not None and last[1] == "mal"
        quiet = last_bad is not None and at - last_bad < MEDIA_HORA
        if said == "mal" and not open_ and at - since >= plazo and not quiet:
            told.append((at, "mal"))
        if said == "bien" and open_ and at - since >= DOS_LECTURAS:
            told.append((at, "bien"))
    return told


lecturas = st.lists(
    st.tuples(
        st.sampled_from([55, 60, 60, 60, 65, 300, 1200]),
        st.sampled_from(["mal", "mal", "mal", "bien", "bien", "?", "-"]),
    ),
    max_size=70,
)
plazos = st.sampled_from([timedelta(0), DOS_LECTURAS, timedelta(minutes=2), timedelta(minutes=15)])


@settings(max_examples=400, deadline=None, report_multiple_bugs=False)
@given(lecturas, plazos)
def test_it_is_told_when_the_rule_says_and_no_other_time(pasos, plazo):
    at, estado, done, read, names = T0, Estado(), [], [], set()
    for seconds, said in pasos:
        at += timedelta(seconds=seconds)
        read.append((at, said))
        seen = vista(said, plazo)
        for aviso in cuenta(estado, [] if seen is None else [seen], at, hora):
            kind = aviso.clave.partition(":")[0]
            done.append((at, kind))
            assert aviso.nivel == ("critica" if kind == "mal" else "informativa")
            assert aviso.nombre not in names
            names.add(aviso.nombre)
        estado = de_ida_y_vuelta(estado)
    assert done == segun_la_regla(read, plazo)
    # And by itself, whatever the model says: wrong and right go in turns, and half an hour apart.
    assert [kind for _, kind in done] == ["mal", "bien"] * (len(done) // 2) + ["mal"] * (
        len(done) % 2
    )
    wrong = [t for t, kind in done if kind == "mal"]
    assert all(b - a >= MEDIA_HORA for a, b in pairwise(wrong))


def test_it_says_since_when_as_its_source_knows_it_and_counts_from_when_it_is_seen():
    """A unit that had been stopped for days when this is installed waits for the second reading."""
    ago = T0 - timedelta(days=3)
    bad = Condicion(CLAVE, "critica", "se ha caído", "ya funciona", desde=ago)
    estado = Estado()
    assert cuenta(estado, [Vista("systemd", (bad,))], T0, hora) == []
    (aviso,) = cuenta(estado, [Vista("systemd", (bad,))], T0 + timedelta(minutes=1), hora)
    assert aviso.texto == f"🔴 se ha caído\n\nDesde: {hora(ago)}"
    assert aviso.at == T0
    good = [T0 + timedelta(minutes=n) for n in (2, 3)]
    assert cuenta(estado, [Vista("systemd")], good[0], hora) == []
    (aviso,) = cuenta(estado, [Vista("systemd")], good[1], hora)
    assert aviso.texto == f"🟢 ya funciona\n\nDesde: {hora(good[0])}"


def test_a_source_that_does_not_answer_says_nothing_of_what_it_looks_at():
    """Seen once and never again: neither that it goes on nor that it is over."""
    estado = Estado()
    bad = Condicion(CLAVE, "aviso", "se ha caído", "ya funciona")
    cuenta(estado, [Vista("systemd", (bad,))], T0, hora)
    other = Vista("disco")
    for n in range(1, 200):
        assert cuenta(estado, [other], T0 + timedelta(minutes=n), hora) == []
    (aviso,) = cuenta(estado, [Vista("systemd", (bad,))], T0 + timedelta(minutes=200), hora)
    assert aviso.at == T0


def hecho(n, tipo="reinicio", nivel="aviso", at=T0):
    return Hecho(f"{tipo}:{n}", tipo, nivel, at, f"{tipo} número {n}")


def test_every_critical_fact_is_told_at_once():
    estado = Estado()
    many = tuple(hecho(n, "alerta", "critica") for n in range(37))
    told = cuenta(estado, [Vista("base", hechos=many)], T0, hora)
    assert [a.clave for a in told] == [f"hecho:{h.clave}" for h in many]
    assert all(a.nivel == "critica" for a in told)


@settings(max_examples=200, deadline=None, report_multiple_bugs=False)
@given(
    st.lists(
        st.lists(st.sampled_from(["reinicio", "arranque", "supuesto"]), max_size=6), max_size=90
    )
)
def test_of_a_kind_the_first_is_told_at_once_and_the_rest_together(pasos):
    """None is lost: each message says how many more there were. And there is one each half hour."""
    estado, at, n, happened, told = Estado(), T0, 0, {}, {}
    pasos = [*pasos, *([[]] * 31)]  # and time for what waits
    for kinds in pasos:
        at += timedelta(minutes=1)
        facts = []
        for kind in kinds:
            n += 1
            facts.append(hecho(n, kind, at=at))
            happened.setdefault(kind, []).append((at, n))
        for aviso in cuenta(estado, [Vista("x", hechos=tuple(facts))], at, hora):
            kind, first = aviso.clave.removeprefix("hecho:").split(":")
            last = aviso.texto.rpartition("\nY ")
            more = int(last[2].split(" ", 1)[0]) if last[1] else 0
            told.setdefault(kind, []).append((at, int(first), more))
        estado = de_ida_y_vuelta(estado)
    assert set(told) == set(happened)
    for kind, messages in told.items():
        numbers = [number for _, number in happened[kind]]
        assert messages[0][0] == happened[kind][0][0]  # the first one, as soon as it is seen
        assert all(b[0] - a[0] >= MEDIA_HORA for a, b in pairwise(messages))
        for _, first, more in messages:
            assert numbers[0] == first
            del numbers[: more + 1]
        assert numbers == []


def test_a_clock_that_goes_back_does_not_leave_anything_waiting():
    estado = Estado()
    bad = Vista("systemd", (Condicion(CLAVE, "aviso", "mal", "bien"),), hechos=(hecho(1),))
    ahead = T0 + timedelta(days=400)
    cuenta(estado, [bad], ahead, hora)
    cuenta(estado, [bad], ahead + timedelta(minutes=1), hora)
    told = []
    for n in range(40):
        seen = bad if n > 2 else Vista("systemd")
        told += cuenta(estado, [seen], T0 + timedelta(minutes=n), hora)
    assert [a.clave.partition(":")[0] for a in told] == ["bien", "mal", "hecho"]


@pytest.mark.parametrize(
    "said",
    [
        None, [], {}, {"version": 2}, {"version": 1, "temas": {}, "grupos": {}, "salida": []},
        {"version": 1, "temas": {"x": {}}, "grupos": {}, "salida": [], "memoria": {}},
        {"version": 1, "temas": {}, "grupos": {"x": 3}, "salida": [], "memoria": {}},
        {"version": 1, "temas": {}, "grupos": {}, "salida": [{"texto": "x"}], "memoria": {}},
        {"version": 1, "temas": {}, "grupos": {}, "salida": [], "memoria": []},
    ],
)  # fmt: skip
def test_what_is_not_a_state_is_told_apart(said):
    with pytest.raises(EstadoIlegible):
        temas.leido(said)


def test_a_state_with_a_level_that_does_not_exist_is_not_one():
    estado = Estado()
    bad = Condicion(CLAVE, "aviso", "mal", "bien")
    cuenta(estado, [Vista("systemd", (bad,))], T0, hora)
    said = temas.escrito(estado)
    said["temas"][CLAVE]["nivel"] = "altísimo"
    with pytest.raises(EstadoIlegible):
        temas.leido(said)
