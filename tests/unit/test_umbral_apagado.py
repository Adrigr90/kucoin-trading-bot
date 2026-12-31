"""The threshold of 02 §12.8.2, over lives whose answer is known by hand."""

import json
import random

import pytest

from tools import umbral_apagado as tool


def test_the_sequence_is_that_of_the_closings_and_not_that_of_the_entries(tmp_path):
    def trade(entry, close):
        return {"symbol": "A", "entry_minute": entry, "exit_minute": close}

    row = {"ejecucion": {"trades": [trade("10:00", "18:00"), trade("11:00", "12:00")]}}
    (tmp_path / "registro.jsonl").write_text(
        json.dumps({"ejecucion": None}) + "\n" + json.dumps(row) + "\n", encoding="utf-8"
    )
    results = [("10:00", 1.0), ("11:00", -1.0)]
    (tmp_path / "escenario.jsonl").write_text(
        "".join(
            json.dumps({"simbolo": "A", "entrada": entry, "r_neto": r}) + "\n"
            for entry, r in results
        ),
        encoding="utf-8",
    )
    assert tool.steps_of(tool.closings(tmp_path)) == [(1, -1.0), (1, 1.0)]


@pytest.mark.parametrize("closed", [[("1", -1.0), ("1", 10.0)], [("1", 10.0), ("1", -1.0)]])
def test_what_closes_in_one_minute_is_one_step_in_whatever_order_it_comes(closed):
    assert tool.steps_of([("0", -4.0), *closed]) == [(1, -4.0), (2, 9.0)]


def test_moving_the_mean_moves_it_per_trade():
    steps = tool.moved([(1, 3.0), (3, 1.0)], 0.5)
    assert steps == [(1, 2.5), (3, -0.5)]
    assert sum(r for _, r in steps) / 4 == 0.5


def test_a_life_ends_with_the_step_that_completes_its_trades():
    done = [n for n, _ in tool.life([(2, 0.0)], 5, random.Random(1))]
    assert done == [2, 4, 6]


def test_the_fall_counts_from_zero_when_nothing_was_ever_won():
    assert tool.switched_off([(1, -1.0)], 5, random.Random(1)) == (4, 5)
    assert tool.switched_off([(2, -1.0)], 5, random.Random(1)) == (8, 10)


def test_a_life_that_always_wins_never_stops():
    assert tool.worst_drop([(1, 1.0)], random.Random(1)) == 0.0
    assert tool.switched_off([(1, 1.0)], 5, random.Random(1)) == (tool.NEVER, tool.NEVER)


def test_the_fall_counts_from_the_best_point_and_not_from_zero(monkeypatch):
    steps = list(enumerate([10.0, -2.0, -3.0, 4.0, -1.0], 1))
    monkeypatch.setattr(tool, "life", lambda *_: iter(steps))
    assert tool.worst_drop([], random.Random(1)) == 5.0
    assert tool.switched_off([], 5, random.Random(1)) == (2, 3)


def test_x_is_the_smallest_step_within_the_accepted_mistakes(monkeypatch):
    drops = iter([12.0] * 8 + [17.0, 26.0])
    monkeypatch.setattr(tool, "PATHS", 10)
    monkeypatch.setattr(tool, "worst_drop", lambda steps, rng: next(drops))
    x, good, bad, _ = tool.threshold([(1, -1.0), (1, 1.0)], random.Random(1))
    assert (x, good) == (20, 0.1)
    assert 0.0 <= bad <= 1.0


@pytest.mark.parametrize(
    ("closed", "inside"),
    [
        ([(299, 0.0), (1, -10.0)], True),  # the step ends exactly at 300
        ([(299, 0.0), (2, -10.0)], True),  # it goes from 299 to 301: the whole step counts
        ([(300, 0.0), (1, -10.0)], False),  # the horizon was already complete
    ],
)
def test_good_and_bad_are_counted_over_the_same_horizon(monkeypatch, closed, inside):
    def life(steps, trades, rng):
        done = 0
        for count, result in closed:
            done += count
            yield done, result
            if done >= trades:
                return

    monkeypatch.setattr(tool, "life", life)
    monkeypatch.setattr(tool, "PATHS", 10)
    monkeypatch.setattr(tool, "MISTAKE", 1.0)
    x, good, bad, _ = tool.threshold([(1, 0.0)], random.Random(1))
    assert (x, good, bad) == (5, float(inside), float(inside))
