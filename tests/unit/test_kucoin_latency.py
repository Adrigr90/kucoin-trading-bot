"""The network latency tool of E4d (point 90), with fake rounds: no network."""

from __future__ import annotations

import ssl

from tools import kucoin_latency


def test_rounds_are_timed_per_host_and_failures_listed_apart() -> None:
    sleeps: list[float] = []
    calls: list[str] = []

    def fake(host: str) -> tuple[str, float, float]:
        calls.append(host)
        if host == "b" and len(calls) == 4:
            raise ssl.SSLError("handshake failed")
        if host == "b" and len(calls) == 6:
            raise TimeoutError("timed out")
        return f"{host}-ip", float(len(calls)), 10.0 * len(calls)

    results = kucoin_latency.measure(("a", "b"), 3, fake, sleeps.append, pause=1.0)
    assert sleeps == [1.0, 1.0]
    assert calls == ["a", "b", "a", "b", "a", "b"]
    a, b = (result.summary() for result in results)
    assert a["rounds_ok"] == 3 and a["errors"] == []
    assert a["addresses"] == ["a-ip"]
    assert a["tcp_ms"] == {"p50": 3.0, "p90": 5.0, "p99": 5.0, "max": 5.0}
    assert b["rounds_ok"] == 1 and b["tls_ms"]["max"] == 20.0
    assert [e.split(":")[0] for e in b["errors"]] == ["round 2", "round 3"]


def test_the_percentile_is_the_nearest_rank() -> None:
    values = [float(v) for v in range(100, 0, -1)]
    assert kucoin_latency.percentile(values, 0.50) == 50.0
    assert kucoin_latency.percentile(values, 0.99) == 99.0


def test_a_host_without_any_good_round_has_no_statistics() -> None:
    def fail(host: str) -> tuple[str, float, float]:
        raise ConnectionRefusedError("refused")

    (result,) = kucoin_latency.measure(("a",), 2, fail, lambda _: None)
    summary = result.summary()
    assert summary["tcp_ms"] is None and summary["rounds_ok"] == 0
    assert len(summary["errors"]) == 2
