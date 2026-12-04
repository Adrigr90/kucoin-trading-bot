"""The network latency to KuCoin from where it runs (02 §13.1, point 5, E4d; point 90).

Usage, from the repository root:  uv run python -m tools.kucoin_latency [--rondas 100]

It never sends a request to the API, so it spends nothing of the REST budget, which the
recorder holds alone on the server (E4-D06): each round opens a TCP connection to port 443
of each host and then completes the TLS handshake (with the certificate checked), and closes
it. It times the two apart with ``time.perf_counter_ns``, after resolving the name: the TCP
connection is one round trip to the edge of KuCoin's network; the handshake adds the next
ones. One round per second. The first address the system gives is used, IPv6 or IPv4.

The percentiles are nearest-rank: with 100 rounds, p99 is the 99th smallest. A round that
fails is listed apart and does not count in them. The output is one JSON document.
"""

from __future__ import annotations

import argparse
import json
import math
import socket
import ssl
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from kbot.kucoin.routes import FUTURES_HOST, UTA_HOST

HOSTS = (UTA_HOST, FUTURES_HOST)
PORT = 443
ROUNDS = 100
PAUSE_SECONDS = 1.0
TIMEOUT_SECONDS = 10.0


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[max(1, math.ceil(fraction * len(ordered))) - 1]


@dataclass
class HostResult:
    host: str
    addresses: list[str] = field(default_factory=list)
    tcp_ms: list[float] = field(default_factory=list)
    tls_ms: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        def stats(values: list[float]) -> dict[str, float] | None:
            if not values:
                return None
            return {
                "p50": round(percentile(values, 0.50), 2),
                "p90": round(percentile(values, 0.90), 2),
                "p99": round(percentile(values, 0.99), 2),
                "max": round(max(values), 2),
            }

        return {
            "host": self.host,
            "addresses": sorted(set(self.addresses)),
            "rounds_ok": len(self.tcp_ms),
            "errors": self.errors,
            "tcp_ms": stats(self.tcp_ms),
            "tls_ms": stats(self.tls_ms),
        }


Round = Callable[[str], tuple[str, float, float]]


def network_round(host: str) -> tuple[str, float, float]:
    """One TCP connection and one TLS handshake to ``host``: the address used and the two
    times in milliseconds. The name is resolved before the clock starts, so the TCP time is
    the connection alone. No byte of HTTP is sent."""
    context = ssl.create_default_context()
    family, kind, protocol, _, address = socket.getaddrinfo(host, PORT, type=socket.SOCK_STREAM)[0]
    raw = socket.socket(family, kind, protocol)
    raw.settimeout(TIMEOUT_SECONDS)
    try:
        started = time.perf_counter_ns()
        raw.connect(address)
        connected = time.perf_counter_ns()
        with context.wrap_socket(raw, server_hostname=host) as secure:
            secure.do_handshake()
            done = time.perf_counter_ns()
    finally:
        raw.close()
    return str(address[0]), (connected - started) / 1e6, (done - connected) / 1e6


def measure(
    hosts: tuple[str, ...],
    rounds: int,
    one_round: Round = network_round,
    sleep: Callable[[float], None] = time.sleep,
    pause: float = PAUSE_SECONDS,
) -> list[HostResult]:
    results = [HostResult(host) for host in hosts]
    for index in range(rounds):
        if index:
            sleep(pause)
        for result in results:
            try:
                address, tcp, tls = one_round(result.host)
            except (OSError, ssl.SSLError) as error:
                result.errors.append(f"round {index + 1}: {type(error).__name__}: {error}")
                continue
            result.addresses.append(address)
            result.tcp_ms.append(tcp)
            result.tls_ms.append(tls)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rondas", type=int, default=ROUNDS)
    arguments = parser.parse_args(argv)
    started = datetime.now(UTC)
    results = measure(HOSTS, arguments.rondas)
    document = {
        "started": started.isoformat(),
        "ended": datetime.now(UTC).isoformat(),
        "rounds": arguments.rondas,
        "hosts": [result.summary() for result in results],
    }
    print(json.dumps(document, indent=2))
    return 0 if all(result.tcp_ms for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
