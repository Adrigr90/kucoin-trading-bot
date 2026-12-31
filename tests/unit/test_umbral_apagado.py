"""The threshold of 02 §12.8.2, over lives whose answer is known by hand."""

import random

from tools import umbral_apagado as tool


def test_the_fall_counts_from_zero_when_nothing_was_ever_won():
    assert tool.trades_until([-1.0], 5, random.Random(1)) == 5


def test_a_life_that_always_wins_never_stops():
    assert tool.worst_drop([1.0], random.Random(1)) == 0.0
    assert tool.trades_until([1.0], 5, random.Random(1)) == tool.HORIZON + 1


def test_the_fall_counts_from_the_best_point_and_not_from_zero(monkeypatch):
    monkeypatch.setattr(tool, "life", lambda *_: iter([10.0, -2.0, -3.0, 4.0, -1.0]))
    assert tool.worst_drop([], random.Random(1)) == 5.0
    assert tool.trades_until([], 5, random.Random(1)) == 3


def test_x_is_the_smallest_step_within_the_accepted_mistakes(monkeypatch):
    drops = iter([12.0] * 8 + [17.0, 26.0])
    monkeypatch.setattr(tool, "PATHS", 10)
    monkeypatch.setattr(tool, "worst_drop", lambda shape, rng: next(drops))
    x, good, bad, _ = tool.threshold([-1.0, 1.0], random.Random(1))
    assert (x, good) == (20, 0.1)
    assert 0.0 <= bad <= 1.0
