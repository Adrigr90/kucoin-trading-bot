"""The threshold X of 02 §12.8.2, for each family evaluated in F5-K3.

X is the smallest multiple of 5 R that switches off, by bad luck, at most 10 % of the
strategies that win 0.10 R a trade, within 300 trades. The shape of the results is that of
the evaluation, in order of entry (so that a block keeps the trades that several contracts
made at the same time), with its mean moved.

    python tools/umbral_apagado.py C:/kbot_historico_kraken/informes
"""

import json
import random
import statistics
import sys
from pathlib import Path

PATHS, BLOCK, SEED = 10_000, 5, 20261231
GOOD, BAD, TRADES, MISTAKE = 0.10, -0.10, 300, 0.10
HORIZON = 1_000


def life(shape, trades, rng):
    """One simulated life: its results, in blocks of consecutive trades."""
    size = len(shape)
    for _ in range(trades // BLOCK):
        start = rng.randrange(size)
        for step in range(BLOCK):
            yield shape[(start + step) % size]


def worst_drop(shape, rng):
    """The largest fall from the best point within TRADES trades."""
    total = best = worst = 0.0
    for result in life(shape, TRADES, rng):
        total += result
        best = max(best, total)
        worst = max(worst, best - total)
    return worst


def trades_until(shape, x, rng):
    """The trade at which the fall reaches x; HORIZON + 1 when it never does."""
    total = best = 0.0
    for number, result in enumerate(life(shape, HORIZON, rng), 1):
        total += result
        best = max(best, total)
        if best - total >= x:
            return number
    return HORIZON + 1


def threshold(results, rng):
    """X, how often it stops a good strategy, and the trades it takes to stop a bad one."""
    mean = statistics.fmean(results)
    good = [result - mean + GOOD for result in results]
    bad = [result - mean + BAD for result in results]
    worst = [worst_drop(good, rng) for _ in range(PATHS)]

    def mistakes(x):
        return sum(drop >= x for drop in worst) / PATHS

    x = next(k for k in range(5, 500, 5) if mistakes(k) <= MISTAKE)
    when = [trades_until(bad, x, rng) for _ in range(PATHS)]
    return x, mistakes(x), sum(n <= TRADES for n in when) / PATHS, statistics.median(when)


def main(folder):
    for path in sorted(Path(folder).glob("*_desarrollo_*/escenario.jsonl")):
        trades = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        trades.sort(key=lambda trade: (trade["entrada"], trade["simbolo"]))
        results = [trade["r_neto"] for trade in trades]
        x, good, bad, median = threshold(results, random.Random(SEED))  # noqa: S311
        print(
            f"{path.parent.name.split('_desarrollo')[0]}: {len(trades)} operaciones, "
            f"{len({trade['simbolo'] for trade in trades})} contratos; X = {x} R; "
            f"buena {good:.1%}, mala {bad:.1%}, mediana {median:.0f}"
        )


if __name__ == "__main__":
    main(sys.argv[1])
