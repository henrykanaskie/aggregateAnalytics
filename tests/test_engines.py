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



@pytest.fixture(scope="module")
def props_engine(games) -> PropsEngine:
    return PropsEngine.build(2026, games=games)


@pytest.mark.needs_data
def test_player_features_ignore_the_week_being_predicted(props_engine, monkeypatch):
    """v2 role features for week W are read strictly from earlier games:
    wildly changing week W's own opportunity data must not move them."""
    from model import player_features as pf
    h = props_engine.history
    w = int(h["week"].max())
    rows = h.filter(pl.col("week") == w).select("player_id", "week", "market", "team", "line").head(300)
    before = pf.attach(rows, 2026).sort("player_id", "market")

    real = pf._opportunity
    def tampered(season):
        o = real(season)
        cols = [c for c in o.columns if c.startswith("x_") or c.endswith(("_short", "_long"))]
        return o.with_columns(pl.when(pl.col("key") == 2026 * 100 + w).then(pl.col(c) * 50 + 99).otherwise(pl.col(c)).alias(c)
                              for c in cols)
    monkeypatch.setattr(pf, "_opportunity", tampered)
    after = pf.attach(rows, 2026).sort("player_id", "market")
    assert before.height == rows.height
    assert before.select(pf.FEATURES_V2).equals(after.select(pf.FEATURES_V2))


@pytest.mark.needs_data
def test_props_tiers_are_nested(props_engine):
    tiers = {t["tier"]: t for t in props_engine.evaluate()["tiers"]}
    assert 0 < tiers["elite"]["n"] <= tiers["strong"]["n"] <= tiers["lean"]["n"]


@pytest.mark.needs_data
def test_wind_record_has_history(games):
    from model.weather import wind_record
    r = wind_record(games.rated)
    assert r["n"] > 300 and 0.5 < r["hit"] < 0.65


# --- a host without the props inputs (no cache needed) ----------------------------

def _bare_engine(history: pl.DataFrame) -> PropsEngine:
    return PropsEngine(season=2026, games=None, history=history, ctx=pl.DataFrame())


def _short_history(weeks: list[int]) -> pl.DataFrame:
    from model.props import FEATURES
    return pl.DataFrame({"week": weeks, "market": ["player_receptions"] * len(weeks)}).with_columns(
        *[pl.lit(1.0).alias(c) for c in FEATURES], pred=pl.lit(5.0), actual=pl.lit(6.0))


@pytest.mark.parametrize("history", [pl.DataFrame(), _short_history([1, 2]), _short_history([3, 4, 5])],
                         ids=["no graded files", "only early weeks", "too few rows to fit"])
def test_props_evaluation_keeps_its_shape_with_nothing_to_score(history):
    """The deployed host starts without the graded predictions. The page maps
    over ``tiers`` and reads ``total``, so both are always there."""
    e = _bare_engine(history).evaluate()
    assert e["total"] is None and e["weeks"] == [] and e["markets"] == []
    assert [(t["tier"], t["n"], t["hit"]) for t in e["tiers"]] == [("elite", 0, None), ("strong", 0, None), ("lean", 0, None)]


def test_props_fits_are_empty_without_history():
    assert _bare_engine(pl.DataFrame()).fits_before(5) == {}


# --- forecasts (no cache, no network) ------------------------------------------------

def test_forecasts_are_fetched_together_and_survive_a_failure(tmp_path, monkeypatch):
    """The predictions page waits on this. Every open-air game is asked for at
    once, and a refresh that fails keeps the last forecast."""
    import json
    import threading
    from datetime import datetime, timedelta, timezone

    from model import weather as wx
    now = datetime.now(timezone.utc)
    sids = list(wx.STADIUMS)[:4]
    slate = pl.DataFrame({"game_id": [f"g{i}" for i in range(4)], "stadium_id": sids,
                          "kickoff": [now + timedelta(days=1)] * 4, "played": [False] * 4})
    cache = tmp_path / "w.json"
    old = {"wind": 3.0, "fetched": now.timestamp() - wx.CACHE_SECONDS - 1}
    cache.write_text(json.dumps({"g3": old}))
    monkeypatch.setattr(wx, "CACHE", cache)
    together = threading.Barrier(4, timeout=5)       # breaks unless all four overlap

    def fetch(lat, lon, when):
        together.wait()
        return None if (lat, lon) == wx.STADIUMS[sids[3]] else {"wind": lat}

    monkeypatch.setattr(wx, "_fetch", fetch)
    out = wx.forecasts(slate)
    assert out["g0"]["wind"] == wx.STADIUMS[sids[0]][0] and out["g0"]["source"] == "forecast"
    assert out["g3"]["wind"] == 3.0
    # The next call is answered from the cache, except the one that failed.
    monkeypatch.setattr(wx, "_fetch", lambda *a: None)
    assert set(wx.forecasts(slate)) == {"g0", "g1", "g2", "g3"}
