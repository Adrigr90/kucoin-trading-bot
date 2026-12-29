"""Which installation a process belongs to (02 §7.11.2): a name, a PostgreSQL cluster with its
database, a directory, a prefix in the bucket and a budget of requests. Nothing else differs
between KuCoin's and Kraken's, and every tool takes it from here.

``KBOT_INSTANCIA`` names it. Without it, it is KuCoin's, with the values it has always had
(KI2); an unknown name stops the tool."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

VARIABLE = "KBOT_INSTANCIA"
KUCOIN = "kucoin"
KRAKEN = "kraken"


class UnknownInstance(RuntimeError):
    """``KBOT_INSTANCIA`` names no installation."""


@dataclass(frozen=True)
class Instance:
    name: str  # that of its exchange, as market.exchange says it
    currency: str  # of the accounts of its ledger (02 §7.12.7, KS5)
    cluster: str  # of PostgreSQL
    port: int
    database: str
    code: Path
    data: Path
    run: Path  # what lives only while the server does
    prefix: str  # of its objects in the bucket
    requests: int  # to the bucket, in the window of 32 days
    saving: int  # above it, only the essential

    @property
    def suffix(self) -> str:
        """Of its units: ``kbot-upload-kraken.service``."""
        return "" if self.name == KUCOIN else f"-{self.name}"

    @property
    def cluster_data(self) -> Path:
        """Where its cluster keeps its data, as PostgreSQL says it (``SHOW data_directory``)."""
        return self.data / "postgresql" / VERSION / self.cluster

    def dsn(self, user: str) -> str:
        """By the socket, with ``peer``. KuCoin's says no port, as always."""
        port = "" if self.name == KUCOIN else f" port={self.port}"
        return f"host={SOCKET_DIR}{port} dbname={self.database} user={user}"

    @property
    def admin_url(self) -> str:
        """Of the migrations, for SQLAlchemy."""
        port = "" if self.name == KUCOIN else f"&port={self.port}"
        return f"postgresql+psycopg://postgres@/{self.database}?host={SOCKET_DIR}{port}"


VERSION = "18"  # of PostgreSQL
SOCKET_DIR = "/var/run/postgresql"
INSTANCES = {
    KUCOIN: Instance(
        name=KUCOIN,
        currency="USDT",
        cluster="main",
        port=5432,
        database="kbot",
        code=Path("/opt/kbot"),
        data=Path("/srv/kbot"),
        run=Path("/run"),
        prefix="",
        requests=45_000,
        saving=40_000,
    ),
    KRAKEN: Instance(
        name=KRAKEN,
        currency="USD",
        cluster="kraken",
        port=5434,  # 5433 is the restores'
        database="kbot_kraken",
        code=Path("/opt/kbot-kraken"),
        data=Path("/srv/kbot/kraken"),
        run=Path("/run/kbot-kraken"),
        prefix="kraken/",
        requests=4_000,
        saving=3_500,
    ),
}


def named(name: str) -> Instance:
    try:
        return INSTANCES[name]
    except KeyError:
        raise UnknownInstance(f"{VARIABLE}={name!r} names no installation") from None


def current(environ: Mapping[str, str] | None = None) -> Instance:
    """An empty value is a mistake of whoever wrote it, not KuCoin's."""
    return named((os.environ if environ is None else environ).get(VARIABLE, KUCOIN))


INSTANCE = current()
