"""The words (``02`` §13.3.4): each alert that the code can give has its own (AV6), and nothing that
is told is too long or has a link (AV9)."""

from __future__ import annotations

import ast
import re
import unicodedata
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args, get_type_hints

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from kbot.avisos import fuentes, textos
from kbot.avisos.envio import MENSAJE, largo
from kbot.avisos.temas import Estado, cuenta
from kbot.avisos.textos import CABE, LARGO, SIGUE
from kbot.capa.riesgo import SinEvaluar
from kbot.risk.gate import ACCOUNT_ORDER

from .apoyo import SIEMPRE, T0, caida, servidor

RAIZ = Path(__file__).resolve().parents[3]

# -- AV6: the places of the code that give an alert, and what each one may say ---------------------

CRITICA, AVISO = {"gravedad": "critica"}, {"gravedad": "aviso"}
AT = "2027-01-02T01:00:00Z"
MUESTRAS = {
    # src/kbot: the module and the function
    "states._finish": [  # and that a block comes or goes, which is not told from here
        ("efecto:1:alerta_liquidacion:liquidacion:p1:incumple:e1", {}),
        ("efecto:1:alerta_liquidacion:liquidacion:p1:cumple:e1", {}),
    ],
    "riesgo.aviso": [
        ("efecto:1:alerta:capa:motivos:e1", CRITICA | {"motivos": {"calibracion": "falta"}}),
        ("efecto:1:alerta:capa:motivos:e2", AVISO | {"motivos": {"rotos": ["BTC"]}}),
    ],
    "comun._decir": [
        ("proceso:svc-risk:1:evaluar:x", CRITICA | {"que": "evaluar:SPOT", "error": "x"}),
    ],
    "tareas_broker._desmentidos": [
        ("proceso:b:1:supuesto:v", AVISO | {"motivo": "supuesto_desmentido", "vida": "v"}),
    ],
    "tareas_broker.sin_asentar": [
        ("proceso:b:1:orden_sin:o", CRITICA | {"motivo": "orden_sin_asentar", "orden": "o"}),
    ],
    "tareas_riesgo.perdidas": [
        ("proceso:r:1:puente_perdido:x", CRITICA | {"motivo": "puente_sin_evaluar", "desde": AT}),
    ],
    "tareas_riesgo._sin_evaluar": [
        (f"proceso:r:1:sin_evaluar:{why}:s", CRITICA | {"motivo": why, "detalle": "x"})
        for why in get_args(get_type_hints(SinEvaluar)["motivo"])
    ],
    "tareas_watchdog.vigilar": [
        ("proceso:w:1:sin_comisiones:nunca", CRITICA | {"motivo": "sin_comisiones", "desde": None}),
    ],
    "tareas_watchdog._parado": [
        ("proceso:w:1:servicio_parado:svc-risk:3",
         CRITICA | {"motivo": "servicio_parado", "servicio": "svc-risk", "estado": "x"}),
        ("proceso:w:1:sin_lotes:b",
         CRITICA | {"motivo": "servicio_parado", "servicio": "svc-ingest", "desde": AT}),
    ],
    # The migrations: the number, and how the name of the alert begins
    "0009 efecto": [],  # those of ``states`` and ``riesgo``, above
    "0010 v_key": [],  # those of the processes, above
    "0009 parada": [("parada:7", CRITICA | {"causa": "no se leen", "parada": "parametros"})],
    "0009 fallido": [("fallido:0199", {"evento": "0199"})],
    "0009 negociable": [("negociable:i1", {"intent_id": "i1", "motivo": "negociable"})],
    "0010 cruce_tardio": [
        ("cruce_tardio:p1:stop", CRITICA | {"motivo": "cruce_tardio", "suceso": "stop"}),
    ],
    "0010 recorrido": [
        ("recorrido:exceso:p1:stop", CRITICA | {"motivo": "recorrido_exceso"}),
        ("recorrido:indeterminado:p1:stop", AVISO | {"motivo": "recorrido_indeterminado"}),
    ],
    "0010 watchdog": [
        (f"watchdog:a{k}", CRITICA | {"actuacion": f"a{k}", "causa": "x", "estado": state})
        for k, state in enumerate(("aplicada", "superada", "en_conflicto"))
    ] + [
        ("watchdog:a9:conflicto",
         CRITICA | {"actuacion": "a9", "estado": "en_conflicto", "motivo": "otro código"}),
    ],
    "0010 objecion": [
        ("objecion:r1:tasa:1", AVISO | {"motivo": "resultado_objetado", "resultado": "r1"}),
    ],
}  # fmt: skip
CASOS = [(clave, dicho) for some in MUESTRAS.values() for clave, dicho in some]


def _calls(function: ast.FunctionDef) -> Iterator[str]:
    """What in this function gives an alert."""
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            first = getattr(node.args[0], "value", None) if node.args else None
            if name == "alertar" or (name == "Effect" and str(first).startswith("alerta")):
                yield name
        elif isinstance(node, ast.Dict):
            said = {getattr(k, "value", 0): getattr(v, "value", 0) for k, v in zip(
                node.keys, node.values, strict=True
            )}  # fmt: skip
            if said.get("kind") == "alerta":
                yield "dict"


def _reasons(function: ast.FunctionDef) -> set[str]:
    return {
        value.value
        for node in ast.walk(function)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if getattr(key, "value", None) == "motivo" and isinstance(value, ast.Constant)
    }


def sitios() -> tuple[set[str], set[str]]:
    """The places of the code that give an alert, and the reasons that are written in them."""
    places, reasons = set(), set()
    for path in sorted((RAIZ / "src" / "kbot").rglob("*.py")):
        if path.parent.name == "avisos":
            continue
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.FunctionDef) and any(_calls(node)):
                places.add(f"{path.stem}.{node.name}")
                reasons |= _reasons(node)
    for path in sorted((RAIZ / "migrations" / "versions").glob("*.sql")):
        text = path.read_text("utf-8")
        assert set(re.findall(r"'(\w+)', 'alertas'", text)) <= {
            "alerta", "fill_recorded", "position_closed",
        }  # fmt: skip
        for call in re.finditer(
            r"'alerta', 'alertas',\s*(?:concat_ws\(':',\s*)?(?:'(\w+):?'|(\w+))([^;]*);", text
        ):
            places.add(f"{path.stem[:4]} {call[1] or call[2]}")
            reasons |= set(
                re.findall(r"\"motivo\":\"(\w+)|'motivo', '(?!recorrido_)(\w+)", call[3])
            )
    return places, {r if isinstance(r, str) else r[0] or r[1] for r in reasons}


def test_the_places_of_the_code_that_give_an_alert_are_these():
    places, reasons = sitios()
    assert places == set(MUESTRAS)
    assert reasons <= set(textos.MOTIVOS), "un motivo nuevo sin palabras"


def test_nobody_else_writes_an_event():
    writes = [
        path.name
        for path in (*RAIZ.glob("migrations/versions/*.sql"), *RAIZ.glob("src/kbot/**/*.py"))
        for _ in re.findall(r"INSERT INTO ops\.events\b", path.read_text("utf-8"))
    ]
    assert writes == ["0009_riesgo.sql"]  # ops.emit_event


@pytest.mark.parametrize(("clave", "dicho"), CASOS, ids=[clave for clave, _ in CASOS])
def test_each_alert_has_its_words(clave, dicho):
    kind, text = textos.alerta(clave, dicho, "XBT/USD")
    assert not text.startswith("Alerta del bot")
    assert "\nMoneda: XBT USD\n" in text and "\nQué hacer: " in text
    assert textos.nivel_de(kind, dicho) == dicho.get(
        "gravedad", "critica" if "incumple" in clave else "aviso"
    )


def test_no_words_are_for_an_alert_that_nobody_gives():
    given = {textos.tipo_de(clave, dicho) for clave, dicho in CASOS}
    assert set(textos.MOTIVOS) <= given


def test_an_alert_that_is_not_known_comes_out_with_its_name():
    kind, text = textos.alerta("proceso:x:1:cosa", {"motivo": "algo_nuevo", "error": "x.py: 3"}, "")
    assert kind == "algo_nuevo"
    assert text == "Alerta del bot: «algo_nuevo».\nDetalle: x py: 3\n" + textos.DILO
    kind, text = textos.alerta("lo:que:sea", {}, None)
    assert text == "Alerta del bot: «lo».\n" + textos.DILO


def test_each_block_of_the_account_has_its_words():
    assert set(textos.BLOQUEOS) == set(ACCOUNT_ORDER)
    bad = fuentes.ve_base(None, ["uno_nuevo"], {}).malas
    assert [(c.nivel, c.plazo, c.mal.partition("\n")[0]) for c in bad] == [
        ("aviso", timedelta(minutes=15), "El bot no abre operaciones: «uno_nuevo»."),
    ]  # fmt: skip


def test_each_unit_of_the_repository_has_its_name():
    names = {
        path.name
        for path in (RAIZ / "deploy").rglob("*")
        if path.suffix in (".service", ".timer", ".path", ".mount")
    }
    assert len(names) > 40
    assert [n for n in sorted(names) if textos.nombre(n.replace("@.", "@7."))[0] == "«"] == []


@pytest.mark.parametrize(
    ("unit", "said"),
    [
        ("svc-ingest-kraken.service", "el grabador de precios de Kraken"),
        ("svc-ingest.service", "el grabador de precios de KuCoin"),
        ("kbot-backup-kraken.timer", "el reloj que lanza la copia de seguridad de Kraken"),
        ("kbot-titulares.timer", "el reloj que lanza el grabador de noticias"),
        ("kbot-restaurar.path", "lo que espera a la restauración de copias"),
        ("kbot-restaurar-ejecutar@1767.service", "la restauración de una copia de KuCoin"),
        ("postgresql@18-kraken.service", "la base de datos de Kraken"),
        ("postgresql@18-main.service", "la base de KuCoin"),
        ("srv-kbot.mount", "el disco de los datos"),
        ("srv-kbot-sftp-copias.mount", "la carpeta «copias» del disco externo"),
        ("srv-kbot-pg-18.mount", "«srv-kbot-pg-18 mount»"),
        ("kbot-alerta-kraken@svc-risk.service", "el apunte de que una pieza ha fallado de Kraken"),
        ("kbot-nuevo-kraken.service", "«kbot-nuevo-kraken service»"),
    ],
)
def test_the_names(unit, said):
    assert textos.nombre(unit) == said


@pytest.mark.parametrize(
    ("at", "now", "said"),
    [
        (datetime(2027, 1, 2, 5, 7, tzinfo=UTC), T0, "06:07 (hora de España)"),
        (datetime(2027, 1, 1, 23, 30, tzinfo=UTC), T0, "00:30 (hora de España)"),
        (datetime(2027, 1, 1, 22, 30, tzinfo=UTC), T0, "23:30 del 1 ene (hora de España)"),
        (datetime(2026, 12, 31, 9, 0, tzinfo=UTC), T0, "10:00 del 31 dic 2026 (hora de España)"),
        (datetime(2027, 7, 2, 5, 7, tzinfo=UTC), T0, "07:07 del 2 jul (hora de España)"),
    ],
)
def test_the_hours_are_of_spain(at, now, said):
    assert textos.hora(at, now) == said


# -- AV9 -------------------------------------------------------------------------------------------

# What Telegram makes of a text that has no format: whatever of this it finds, can be touched.
ENLACES = re.compile(
    r"\w+://"
    r"|[^\W_][\w-]*\.[^\W\d_]{2}"  # kraken.com, main.py
    r"|\d(?:\.\d{1,3}){3}"  # 10.0.0.1
    r"|@\w|#\w|(?:^|\s)/\w"
)
PIEZAS = st.sampled_from([
    "http://x.com/a?b=1", "https://t.me/estafa", "tg://resolve?domain=x", "kraken.com", "a.b.c",
    "main.py", "10.0.0.1", "@nombre", "#etiqueta", "/start", "user@host.com", "1.5", "0.00001",
    "www.ñandú.es", "t.me/x", "C:\\dir\\a.txt", "...", "fin.Nuevo", "x.1y", "1.y", "\u2066", "\n",
    "\x00", "🙂" * 9, "😀.com", " ", ":", ".", "/", "-", "_", "HTTP://", "ftp://h", "a.\u200bcom",
])  # fmt: skip
TEXTOS = st.lists(st.one_of(PIEZAS, st.text(max_size=12)), max_size=60).map("".join)


def hora(at: datetime) -> str:
    return textos.hora(at, T0)


@settings(deadline=None, report_multiple_bugs=False)
@given(
    clave=TEXTOS, motivo=TEXTOS, error=TEXTOS, simbolo=TEXTOS, servicio=TEXTOS, bloqueo=TEXTOS,
    unidad=TEXTOS, repite=st.integers(1, 60),
)  # fmt: skip
def test_nothing_that_is_told_has_a_link_or_is_too_long(
    clave, motivo, error, simbolo, servicio, bloqueo, unidad, repite
):
    """What goes to the phone, with its marks and its hours, whatever the error says."""
    error = error * repite
    said = [
        {"motivo": motivo, "error": error}, {"motivo": "servicio_parado", "servicio": servicio},
        {"que": error}, {"actuacion": 1, "estado": motivo, "causa": error}, {"error": error},
    ]  # fmt: skip
    alerts = tuple(
        fuentes.Alerta(n, f"{clave}{n}", one | CRITICA, simbolo, T0) for n, one in enumerate(said)
    )
    memory = {"reinicios": {unidad: 0}, "habilitadas": [unidad * repite], "arranque": "b0"}
    unit = fuentes.Unidad(
        nombre=unidad, carga=motivo, archivo="enabled", una_vez=False, activo="failed",
        detalle="", resultado=error, reinicios=3, vuelta="", lanza=(), desde=None, acabo_bien=None,
    )  # fmt: skip
    state = Estado()
    views = [
        fuentes.ve_base(fuentes.Lectura("b", 0, 9, frozenset(), alerts), [bloqueo], {}),
        fuentes.ve_systemd(servidor(unit, caida(SIEMPRE)), memory, T0),
        fuentes.ve_fuentes({name: error for name in fuentes.QUE}),
    ]
    told = cuenta(state, views, T0, hora) + cuenta(state, views, T0 + timedelta(hours=1), hora)
    told += cuenta(state, [fuentes.ve_base(None, [], {})], T0 + timedelta(hours=2), hora)
    assert len(told) >= 10
    for one in told:
        assert largo(one.texto) <= CABE + 200 < MENSAJE
        assert not ENLACES.search(one.texto), one.texto
        assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e]", one.texto)


@settings(deadline=None, report_multiple_bugs=False)
@given(TEXTOS)
def test_what_is_cleaned_stays_clean_and_keeps_the_rest(text):
    once = textos.limpio(text, 10_000)
    assert textos.limpio(once, 10_000) == once
    assert not ENLACES.search(once) and once == once.strip()
    text = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text)
    plain = re.sub(r"[^a-zA-Z0-9ñú]", "", re.sub(r"\w[\w+.-]*://\S*", "", text))
    left = re.sub(r"[^a-zA-Z0-9ñú]", "", once.replace("(dirección)", ""))
    assert left == plain


@pytest.mark.parametrize("text", ["1.5 y 0.00001", "3,2 GB", "15:04:05", "a-b_c (d) 50 %", "¿Qué?"])
def test_what_is_no_link_stays_as_it_is(text):
    assert textos.limpio(text) == text


def test_what_is_not_written_here_is_cut():
    assert textos.limpio("a" * LARGO) == "a" * LARGO
    assert textos.limpio("a" * (LARGO + 1)) == "a" * (LARGO - 1) + "…"


@settings(deadline=None, report_multiple_bugs=False)
@given(st.text(max_size=300), st.integers(len(SIGUE), 400))
@example("🔴" * 200, 300)  # 200 letters, that Telegram counts as 400
@example("🔴" * 150, 300)
@example("a" + "🔴" * 200, 300)  # the cut falls in the middle of one
def test_a_notice_that_does_not_fit_is_cut_and_says_it(text, most):
    done = textos.cabe(text, most)
    assert largo(done) <= most
    if largo(text) <= most:
        assert done == text
    else:
        assert done.endswith(SIGUE) and text.startswith(done.removesuffix(SIGUE))
        assert largo(done) >= most - 1  # not one of those that count as two cut by half
