"""The two prediction engines: shape checks, plus the guard that matters most,
that a week's props are predicted only from earlier weeks."""

import polars as pl
import pytest

from model.engine import GameEngine
from model.props import PropsEngine


@pytest.fixture(scope="module")
def games() -> GameEngine:
    return GameEngine.build()


@pytest.mark.needs_data
def test_slate_is_one_row_per_game_with_sane_numbers(games):
    s = games.slate(2025, 10)
    assert s.height > 0
    assert s["game_id"].n_unique() == s.height
    assert s["pred_win_prob"].is_between(0, 1).all()
    # The predicted score must reproduce the predicted margin.
    diff = (s["pred_home_pts"] - s["pred_away_pts"] - s["pred_margin"]).abs()
    assert diff.max() < 1e-9


@pytest.mark.needs_data
def test_backtest_covers_every_season(games):
    b = games.backtest(since=2015)
    seasons = [r["season"] for r in b["by_season"]]
    assert seasons[0] == 2015 and seasons == sorted(seasons)
    assert 0.55 < b["total"]["straight_up"] < 0.75, "far outside what any NFL model achieves"


@pytest.mark.needs_data
def test_power_ratings_are_one_per_team(games):
    p = games.power_ratings(2025, 10)
    assert p["team"].n_unique() == p.height == 32


@pytest.mark.needs_data
def test_props_week_ignores_its_own_results(games):
    """THE GUARD. Rewriting week W's actual results must not move the
    predictions for week W, because the fit only sees weeks before it."""
    eng = PropsEngine.build(2026, games=games)
    if eng.history.height == 0:
        pytest.skip("no graded props cached")
    w = int(eng.history["week"].max())
    before = {m: (f.coef.copy() if f else None) for m, f in eng.fits_before(w).items()}

    tampered = PropsEngine(season=eng.season, games=eng.games, ctx=eng.ctx,
                           history=eng.history.with_columns(
                               actual=pl.when(pl.col("week") == w).then(pl.col("actual") * 10)
                               .otherwise(pl.col("actual"))))
    after = tampered.fits_before(w)
    for m, coef in before.items():
        if coef is None:
            assert after[m] is None
        else:
            assert (after[m].coef == coef).all(), f"{m}: week {w}'s own results leaked into its fit"
