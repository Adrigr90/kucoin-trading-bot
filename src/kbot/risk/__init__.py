"""The risk calculation of Phase 4 (spec 02 §6.9): a pure library.

It opens no database and no network and never reads the clock: the instant is the ``at`` of the
snapshot. The same code serves the backtest and the paper trading (02 §0, principle 3); the
transactional layer that calls it is F5's. Decisions and risk states are F4-E3's.
"""
