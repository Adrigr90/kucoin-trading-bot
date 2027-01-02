"""The second program (``02`` §12.9.10, SB12 and SB10): it says the same as the first one in worlds
made at random, and it lets nothing pass that has been changed."""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kbot.sombra import cuadra, rehace
from kbot.sombra.cuadra import NoCuadra
from kbot.sombra.cuenta import Cuenta
from kbot.sombra.sigue import Declarado, a_las
from tests.unit.sombra.azar import DE_MARZO, LA_ULTIMA, hecha
from tests.unit.sombra.marcha import ARRANQUE, MARZO, VERSION, Marcha

# Between them, everything that a book can say.
MUNDOS = {"marzo": (415, DE_MARZO), "final": (505, LA_ULTIMA), "sin contado": (504, LA_ULTIMA)}
LIBROS = ("cartera", "testigo", "diario")


@pytest.fixture(scope="module")
def mundos(tmp_path_factory) -> dict[str, Path]:
    salida = {}
    for nombre, (semilla, cuando) in MUNDOS.items():
        salida[nombre] = tmp_path_factory.mktemp("mundo")
        hecha(salida[nombre], semilla, cuando)
    return salida


def comprueba(mundo: Path, salida: Path | None = None) -> str:
    return cuadra.cuadra(mundo / "cap", salida or mundo / "sal", mundo / "raiz")


def lee(salida: Path) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    libros = {
        x: [*map(json.loads, gzip.decompress((salida / f"{x}.jsonl.gz").read_bytes()).splitlines())]
        for x in LIBROS
    }
    return libros, json.loads((salida / "resumen.json").read_bytes())


def otra(mundo: Path, destino: Path, cambia: Callable[[Any, Any], None]) -> Path:
    """What came out of a world with something changed, and with its fingerprints made again: who
    changes a book can also do that."""
    libros, resumen = lee(mundo / "sal")
    cambia(libros, resumen)
    destino.mkdir(exist_ok=True)
    for nombre, lineas in libros.items():
        cuerpo = gzip.compress("".join(json.dumps(x) + "\n" for x in lineas).encode(), 1)
        (destino / f"{nombre}.jsonl.gz").write_bytes(cuerpo)
        resumen["huellas"][f"{nombre}.jsonl.gz"] = hashlib.sha256(cuerpo).hexdigest()
    (destino / "resumen.json").write_text(json.dumps(resumen), encoding="utf-8")
    return destino


def hojas(x: Any, ruta: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    """The way to each thing that something says."""
    if isinstance(x, dict | list) and x:
        for k, y in x.items() if isinstance(x, dict) else enumerate(x):
            yield from hojas(y, (*ruta, k))
    else:
        yield ruta


def cambiada(x: Any, ruta: tuple[Any, ...]) -> Any:
    """The same, with that one a little different."""
    x = copy.deepcopy(x)
    de = x
    for k in ruta[:-1]:
        de = de[k]
    de[ruta[-1]] = _otra(de[ruta[-1]])
    return x


def _otra(x: Any) -> Any:
    if isinstance(x, bool):
        return not x
    if isinstance(x, int):
        return x + 1
    if x is None or isinstance(x, dict | list):
        return "0.5"
    try:
        # As little as anybody would notice, in a figure of the account.
        return str(Decimal(x) + Decimal("1e-12") * max(1, abs(Decimal(x))))
    except ArithmeticError:
        pass
    try:
        return (datetime.fromisoformat(x) + timedelta(days=1)).isoformat()
    except ValueError:
        return x + "x"


@pytest.mark.parametrize("nombre", MUNDOS)
def test_the_two_programs_say_the_same(mundos, nombre):
    """SB12: every line and every figure, and it has looked at all of them."""
    (libros, resumen), tomas = lee(mundos[nombre] / "sal"), 0
    for x in resumen["tomas"].values():
        tomas += x["cuantas"]
    assert comprueba(mundos[nombre]) == (
        f"{tomas} tomas y {len(libros['cartera']) + len(libros['testigo'])} apuntes"
    )


def clase(x: Mapping[str, Any]) -> str:
    return x["que"] if x["que"] != "rechaza" else f"rechaza {x['accion']}"


def test_these_worlds_have_everything(mundos):
    hay, convierten = set(), 0
    for mundo in mundos.values():
        libros, resumen = lee(mundo / "sal")
        hay |= {clase(x) for c in ("cartera", "testigo") for x in libros[c]}
        convierten += sum(
            Decimal(x["partidas"]["conversiones"]["mayor"]) > 0 for x in resumen["cuentas"].values()
        )
    assert hay == {
        "empieza", "hora", "orden", "rechaza orden", "abre", "rechaza abre", "encadena",
        "rechaza encadena", "vende", "vence", "cierra", "rechaza cierra", "retira",
        "retira_monedas", "valora", "duda",
    }  # fmt: skip
    assert convierten


def test_nothing_that_a_line_says_can_be_changed(mundos, monkeypatch):
    """Each thing of the first lines of each kind, one at a time, in the account that has come to
    that line."""
    de_verdad = cuadra.Repaso._apunte
    vistas: Counter[tuple[str, str, bool]] = Counter()
    pasan: dict[str, set[Any]] = defaultdict(set)
    probadas: Counter[str] = Counter()
    ajeno: dict[int, Any] = {}

    def espia(self, x, donde):
        clave = (self.nombre, clase(x), len(self.e.bolsas) == 3)
        vistas[clave] += 1
        if vistas[clave] <= 2:
            # Who looks for the deliveries is another one, that keeps nothing of what is tried.
            if id(self.de) not in ajeno:
                ajeno[id(self.de)] = copy.copy(self.de)
            otro = ajeno[id(self.de)]
            otro.entregas, otro.miradas = [], []
            memoria = {id(y): y for y in (self.apuntes, self.foto, self.lista, self.n)}
            memoria[id(self.de)] = otro
            for ruta in hojas(x):
                suyo = copy.deepcopy(self, dict(memoria))
                probadas[clase(x)] += 1
                try:
                    de_verdad(suyo, cambiada(x, ruta), donde)
                except (NoCuadra, LookupError, ArithmeticError, TypeError, ValueError):
                    continue
                pasan[clase(x)].add(ruta)
        return de_verdad(self, x, donde)

    monkeypatch.setattr(cuadra.Repaso, "_apunte", espia)
    for mundo in mundos.values():
        vistas.clear()
        comprueba(mundo)
    # Why it was a doubt is told in words: that there was one, and where, is looked at. Of what an
    # order should leave, what its contract admits, and this changes less than that.
    decide = {("decidido",)}
    assert pasan == {"duda": {("porque",)}, "orden": decide, "rechaza orden": decide}
    assert min(probadas.values()) > 10


# Of the summary, what this program does not look at: what was decided, what could be seen, and what
# is concluded from both. And what it starts from.
NO_MIRA = {"version", "concluye", "visto", "dinero", "primas", "comisiones"}


def test_what_the_summary_says_cannot_be_changed_either(mundos, monkeypatch):
    de_verdad, pasan, probadas = cuadra.Comprobador._compara_el_resumen, set(), 0

    def espia(self):
        nonlocal probadas
        entero = self.resumen
        for ruta in hojas(entero):
            if ruta[0] in {"arranque", "hasta", "huellas", "revisiones"}:
                continue  # those of the reviews are looked at when their time comes
            self.resumen = cambiada(entero, ruta)
            probadas += 1
            try:
                de_verdad(self)
            except (NoCuadra, ValueError, LookupError, TypeError):
                continue
            pasan.add(ruta[0])
        self.resumen = entero
        return de_verdad(self)

    monkeypatch.setattr(cuadra.Comprobador, "_compara_el_resumen", espia)
    for mundo in mundos.values():
        comprueba(mundo)
    assert pasan <= NO_MIRA
    assert probadas > 1000


def test_nor_what_a_review_says(mundos, monkeypatch):
    """Each review, with its figures one at a time. Of the third stop, only that it says what its
    figure does: that figure comes from what was decided."""
    de_verdad, pasan, probadas = cuadra.Comprobador._revisa, set(), 0

    def espia(self, dia):
        nonlocal probadas
        entero, n = self.resumen, self.revisadas
        for ruta in hojas(entero["revisiones"][n]):
            suyo = copy.copy(self)
            suyo.paradas, suyo.dudosas = [*self.paradas], dict(self.dudosas)
            suyo.resumen = entero | {"revisiones": [*entero["revisiones"]]}
            suyo.resumen["revisiones"][n] = cambiada(entero["revisiones"][n], ruta)
            probadas += 1
            try:
                de_verdad(suyo, dia)
            except (NoCuadra, ValueError, LookupError, TypeError):
                continue
            pasan.add(ruta)
        return de_verdad(self, dia)

    monkeypatch.setattr(cuadra.Comprobador, "_revisa", espia)
    for mundo in mundos.values():
        comprueba(mundo)
    assert pasan == set()
    assert probadas > 100


def quita(donde: str, cual: Callable[[Mapping[str, Any]], bool], quedan: int = 0):
    """Without one of the lines of a book, or with it twice."""

    def cambia(libros, resumen):
        i = next(i for i, x in enumerate(libros[donde]) if i > 30 and cual(x))
        libros[donde][i : i + 1] = [libros[donde][i]] * quedan

    return cambia


@pytest.mark.parametrize(
    "cambia",
    [
        quita("testigo", lambda x: x["que"] == "hora"),
        quita("cartera", lambda x: x["que"] == "valora"),
        quita("cartera", lambda x: x["que"] == "orden"),
        quita("cartera", lambda x: x["que"] == "orden", 2),
        quita("testigo", lambda x: x["que"] == "valora", 2),
        quita("testigo", lambda x: x["que"] == "vence"),
        lambda libros, resumen: libros["cartera"].pop(),
        lambda libros, resumen: libros["testigo"].append(libros["testigo"][-1]),
        lambda libros, resumen: libros["cartera"].insert(40, libros["cartera"].pop(41)),
        lambda libros, resumen: resumen["revisiones"].append(resumen["revisiones"][-1]),
        lambda libros, resumen: resumen["revisiones"].clear(),
    ],
)
def test_a_book_without_a_line_or_with_one_more(mundos, tmp_path, cambia):
    mundo = mundos["marzo"]
    with pytest.raises(NoCuadra):
        comprueba(mundo, otra(mundo, tmp_path / "sal", cambia))


def test_a_doubt_cannot_be_kept_quiet(mundos, tmp_path):
    """Without its line, the accounts of outside go on as if they still said something."""
    mundo = mundos["marzo"]

    def calla(libros, resumen):
        assert any(x["que"] == "duda" for x in libros["testigo"])
        libros["testigo"] = [x for x in libros["testigo"] if x["que"] != "duda"]

    with pytest.raises(NoCuadra, match="es dudosa y no lo dice"):
        comprueba(mundo, otra(mundo, tmp_path / "sal", calla))


def test_the_same_book_written_again_is_good(mundos, tmp_path):
    """What the others fail for is what they have changed."""
    mundo = mundos["marzo"]
    assert comprueba(mundo, otra(mundo, tmp_path / "sal", lambda libros, resumen: None))


def test_a_book_that_is_not_that_of_its_summary(mundos, tmp_path):
    mundo = mundos["marzo"]
    salida = otra(mundo, tmp_path / "sal", lambda libros, resumen: None)
    (salida / "diario.jsonl.gz").write_bytes(gzip.compress(b"{}\n"))
    with pytest.raises(NoCuadra, match=r"diario\.jsonl\.gz: no es el del resumen"):
        comprueba(mundo, salida)


# A failure of the first program.


def test_a_conversion_that_was_skipped_is_seen_even_if_the_next_one_makes_up_for_it(
    tmp_path, monkeypatch
):
    """SB12: the figures of the end are the same to the cent, and the book is wrong."""
    g = Marcha(tmp_path / "cap")
    g.monedas()
    g.antes()
    g.horas(ARRANQUE, 0, 1)
    # Up to the expiry: the first future takes some dollars more than there are, and the second one
    # comes at that same instant.
    g.monedas(xbt=61000, eth=3050)
    for moneda, precio in (("XBT", 61000), ("ETH", 3050)):
        g.minutos(moneda, MARZO, precio)
    g.horas(MARZO, 7, 8, 9)
    bien = corre(g, tmp_path, "bien", a_las(MARZO, 10))
    saltadas = se_salta_una_de_cada_bolsa(monkeypatch)
    mal = corre(g, tmp_path, "mal", a_las(MARZO, 10))
    assert len(saltadas) == 3
    unas, otras = (lee(x)[1]["cuentas"]["testigo"] for x in (bien, mal))
    for cifra in ("valor", "exceso", "k"):
        una, otra_ = (Decimal(x[cifra]["centro"]) for x in (unas, otras))
        assert abs(una - otra_) < Decimal("0.01"), cifra
    assert comprueba(tmp_path, bien)
    with pytest.raises(
        NoCuadra, match=r"testigo, apunte \d+ \(vence, 2027-03-26T08.*bolsas, centro"
    ):
        comprueba(tmp_path, mal)


def se_salta_una_de_cada_bolsa(monkeypatch) -> list[Decimal]:
    de_verdad, saltadas = Cuenta._convierte, {}

    def convierte(self, b):
        if b.usd < 0 and id(b) not in saltadas:
            saltadas[id(b)] = b.usd
        else:
            de_verdad(self, b)

    monkeypatch.setattr(Cuenta, "_convierte", convierte)
    return saltadas


@pytest.mark.parametrize("arranque", [ARRANQUE, ARRANQUE + timedelta(days=7)])
def test_the_capital_by_its_time_with_a_toma_of_eight_twenty(tmp_path, arranque):
    """SB10: 10,000 $ that nobody touches are 10,000 $ by the time they have been there, with the
    part of the last hour, and the toma of 08:20 is not one hour more. Without any operation there
    is no excess, and it proves nothing."""
    g = Marcha(tmp_path / "cap", arranque)
    g.monedas()
    g.antes()
    for i in range(2):
        g.horas(arranque + timedelta(days=i))
    salida = corre(g, tmp_path, hasta=a_las(arranque + timedelta(days=2)))
    libros, resumen = lee(salida)
    suya = resumen["cuentas"]["cartera"]
    fin = datetime.fromisoformat(libros["cartera"][-1]["t"])
    horas = Decimal(round((fin - a_las(arranque)).total_seconds())) / 3600
    assert Decimal(suya["k"]["centro"]) == pytest.approx(10000 * horas / 8760, rel=Decimal("1e-28"))
    assert horas == 48
    assert {Decimal(x) for x in suya["exceso"].values()} == {0}
    assert comprueba(tmp_path, salida)


def corre(g: Marcha, carpeta: Path, nombre: str = "sal", hasta: Any = None) -> Path:
    """What comes out of some captures, as the command leaves it."""
    g.decide(carpeta / "dec")
    config = carpeta / "raiz" / "config" / "sombra"
    config.mkdir(parents=True, exist_ok=True)
    for x in ("cartera66.json", "declaraciones.json"):
        (config / x).write_bytes((cuadra.RAIZ / "config" / "sombra" / x).read_bytes())
    hecho = rehace.rehace(
        carpeta / "cap", carpeta / "dec", Declarado(), VERSION, g.arranque, hasta
    )  # fmt: skip
    (carpeta / nombre).mkdir()
    for archivo, cuerpo in rehace.archivos(hecho).items():
        (carpeta / nombre / archivo).write_bytes(cuerpo)
    return carpeta / nombre


# It is another program.


def test_it_shares_no_code(mundos):
    """With nothing of kbot within reach, it does the same."""
    mundo = mundos["marzo"]
    orden = (
        "import runpy, sys; sys.argv = ['cuadra', *sys.argv[1:]]; "
        f"m = runpy.run_path({str(cuadra.__file__)!r}); "
        "from pathlib import Path; print(m['cuadra'](*map(Path, sys.argv[1:]))); "
        "assert not [x for x in sys.modules if x.startswith('kbot')]"
    )
    hecho = subprocess.run(
        [sys.executable, "-I", "-c", orden, *(str(mundo / x) for x in ("cap", "sal", "raiz"))],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert hecho.returncode == 0, hecho.stderr
    assert hecho.stdout.strip() == comprueba(mundo)
