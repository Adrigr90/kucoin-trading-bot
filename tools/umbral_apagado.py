"""The threshold X of 02 §12.8.2, for each family evaluated in F5-K3.

X is the smallest multiple of 5 R that switches off, by bad luck, at most 10 % of the simulated
strategies that win 0.10 R a trade, within 300 trades.

The sequence is the one the rule watches: the trades in order of closing, and all those that
close in the same minute are one step, with the sum of their results. A simulated life takes
blocks of consecutive steps, so that contracts that fall together stay together.

"Within 300 trades" takes in the whole step that reaches or passes the trade 300, for the good
strategies and for the bad ones: a step is never split.

    python tools/umbral_apagado.py C:/kbot_historico_kraken/informes
"""

import json
import math
import random
import statistics
import sys
from itertools import groupby
from pathlib import Path

PATHS, BLOCK, SEED = 10_000, 5, 20261231
GOOD, BAD, TRADES, MISTAKE = 0.10, -0.10, 300, 0.10
HORIZON = 1_000
NEVER = math.inf


def read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def closings(folder):
    """The (minute of closing, result) of each trade of a report, in the adverse scenario."""
    exits = {}
    for row in read_lines(folder / "registro.jsonl"):
        if row["ejecucion"] is None:  # a contract without data in that window
            continue
        for trade in row["ejecucion"]["trades"]:
            key = (trade["symbol"], trade["entry_minute"])
            if key in exits:
                raise ValueError(f"two trades of one contract in one minute: {key}")
            exits[key] = trade["exit_minute"]
    return [
        (exits[trade["simbolo"], trade["entrada"]], trade["r_neto"])
        for trade in read_lines(folder / "escenario.jsonl")
    ]


def steps_of(closed):
    """What the rule sees: for each minute with closings, how many and the sum of them."""
    ordered = sorted(closed)
    steps = []
    for _, group in groupby(ordered, key=lambda trade: trade[0]):
        results = [result for _, result in group]
        steps.append((len(results), sum(results)))
    return steps


def life(steps, trades, rng):
    """One simulated life, in blocks of consecutive steps, up to ``trades`` closed trades."""
    size, done = len(steps), 0
    while True:
        start = rng.randrange(size)
        for offset in range(BLOCK):
            count, result = steps[(start + offset) % size]
            done += count
            yield done, result
            if done >= trades:
                return


def worst_drop(steps, rng):
    """The largest fall from the best point within TRADES trades."""
    total = best = worst = 0.0
    for _, result in life(steps, TRADES, rng):
        total += result
        best = max(best, total)
        worst = max(worst, best - total)
    return worst


def switched_off(steps, x, rng):
    """The trades closed before and after the step where the fall reaches x; or never."""
    total = best = 0.0
    before = 0
    for done, result in life(steps, HORIZON, rng):
        total += result
        best = max(best, total)
        if best - total >= x:
            return before, done
        before = done
    return NEVER, NEVER


def moved(steps, mean):
    """The same steps with another mean per trade."""
    now = sum(result for _, result in steps) / sum(count for count, _ in steps)
    return [(count, result + count * (mean - now)) for count, result in steps]


def threshold(steps, rng):
    """X, how often it stops a good strategy, and the trades it takes to stop a bad one."""
    good, bad = moved(steps, GOOD), moved(steps, BAD)
    worst = [worst_drop(good, rng) for _ in range(PATHS)]

    def mistakes(x):
        return sum(drop >= x for drop in worst) / PATHS

    x = next(k for k in range(5, 500, 5) if mistakes(k) <= MISTAKE)
    off = [switched_off(bad, x, rng) for _ in range(PATHS)]
    caught = sum(before < TRADES for before, _ in off) / PATHS
    return x, mistakes(x), caught, statistics.median(done for _, done in off)


def main(folder):
    for path in sorted(Path(folder).glob("*_desarrollo_*")):
        closed = closings(path)
        steps = steps_of(closed)
        x, good, bad, median = threshold(steps, random.Random(SEED))  # noqa: S311
        print(
            f"{path.name.split('_desarrollo')[0]}: {len(closed)} operaciones en {len(steps)} "
            f"cierres; X = {x} R; buena {good:.1%}, mala {bad:.1%}, mediana {median:.0f}"
        )


if __name__ == "__main__":
    main(sys.argv[1])
