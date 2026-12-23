"""The game prediction engine: Elo, adjusted for who is starting at quarterback,
plus a points model so every game gets a predicted score.

    from model.engine import GameEngine
    eng = GameEngine.build()
    eng.slate(2026, 14)      # one row per game in the week
    eng.backtest()           # how the engine has done, season by season

Everything here is causal: a game's prediction uses only games before it. The
one exception is the starting quarterback of an already-played game, taken from
``schedules`` (filled in after the fact). That is the backtest's "known starter"
assumption; live games use :func:`model.qb.starting_qbs` instead, which only
looks at information available before kickoff.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

import polars as pl

from model.elo import BREAK_EVEN, EloParams, run_elo
from model.qb import qb_adjustment, qb_form, qb_game_value, starting_qbs
from nfl.evaluate import fit_sigma
from nfl.games import load_games

MODEL_VERSION = "engine-v1"

#: Points per unit of EPA-per-dropback difference between the starter and the
#: team's usual starter. Fitted by :func:`fit_points_per_epa` on 2010-2025
#: (MAE against the actual margin); re-run it after a season to refresh.
POINTS_PER_EPA = 15.0

#: Half-life, in games, of the team scoring form behind the points model.
SCORING_HALF_LIFE = 10.0

#: Weight on the market total when one exists. The market total is a very
#: strong forecaster; our own estimate is mostly there for games without one.
MARKET_TOTAL_WEIGHT = 0.6

SIGMA_FROM = 2018


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _attach_live_starters(games: pl.DataFrame, season: int, week: int) -> pl.DataFrame:
    """Fill in the starting quarterbacks of unplayed games in one week."""
    target = (pl.col("season") == season) & (pl.col("week") == week) & ~pl.col("played")
    if games.filter(target).height == 0:
        return games
    s = starting_qbs(season, week).select("team", "player_id", "player_name")
    home = s.rename({"team": "home", "player_id": "_hid", "player_name": "_hname"})
    away = s.rename({"team": "away", "player_id": "_aid", "player_name": "_aname"})
    g = games.join(home, on="home", how="left").join(away, on="away", how="left")
    return g.with_columns(
        home_qb_id=pl.when(target).then(pl.col("_hid")).otherwise(pl.col("home_qb_id")),
        away_qb_id=pl.when(target).then(pl.col("_aid")).otherwise(pl.col("away_qb_id")),
        home_qb_name=pl.when(target).then(pl.col("_hname")).otherwise(pl.col("home_qb_name")),
        away_qb_name=pl.when(target).then(pl.col("_aname")).otherwise(pl.col("away_qb_name")),
    ).drop("_hid", "_aid", "_hname", "_aname")


def _scoring_form(games: pl.DataFrame) -> pl.DataFrame:
    """Each team's offensive and defensive points form ENTERING each game,
    relative to the league average, from an exponentially weighted history."""
    played = games.filter(pl.col("played"))
    lg = float(pl.concat([played["home_score"], played["away_score"]]).cast(pl.Float64).mean())
    long = pl.concat([
        games.select("game_id", "season", "week", pl.col("home").alias("team"),
                     pl.col("home_score").cast(pl.Float64).alias("pf"),
                     pl.col("away_score").cast(pl.Float64).alias("pa")),
        games.select("game_id", "season", "week", pl.col("away").alias("team"),
                     pl.col("away_score").cast(pl.Float64).alias("pf"),
                     pl.col("home_score").cast(pl.Float64).alias("pa")),
    ]).sort("team", "season", "week")
    ew = dict(half_life=SCORING_HALF_LIFE, ignore_nulls=True)
    long = long.with_columns(
        off=(pl.col("pf") - lg).ewm_mean(**ew).shift(1).over("team"),
        dfn=(pl.col("pa") - lg).ewm_mean(**ew).shift(1).over("team"),
    ).with_columns(pl.col("off", "dfn").fill_null(0.0))
    return long.select("game_id", "team", "off", "dfn"), lg


@dataclass
class GameEngine:
    rated: pl.DataFrame      # one row per game, every season, with predictions
    sigma: float
    league_points: float

    # ------------------------------------------------------------------ build
    @classmethod
    def build(cls, season: int | None = None, week: int | None = None,
              points_per_epa: float = POINTS_PER_EPA) -> "GameEngine":
        games = load_games()
        if season is not None and week is not None:
            games = _attach_live_starters(games, season, week)

        form = qb_form(_qb_values())
        games = qb_adjustment(games, form, points_per_epa=points_per_epa)
        rated = run_elo(games, EloParams()).join(
            games.select("game_id", "kickoff", "gameday", "played", "home_score", "away_score",
                         "home_qb_id", "away_qb_id", "home_qb_name", "away_qb_name",
                         "home_qb_adj", "away_qb_adj", "qb_adj_diff", "neutral", "game_type",
                         "home_moneyline", "away_moneyline", "stadium_id", "roof", "wind", "temp"),
            on="game_id", how="left",
        )

        recent = rated.filter((pl.col("season") >= SIGMA_FROM) & pl.col("margin").is_not_null())
        sigma = fit_sigma(recent["pred_margin"], recent["margin"])

        sf, lg = _scoring_form(games)
        h = sf.rename({"team": "home", "off": "h_off", "dfn": "h_def"})
        a = sf.rename({"team": "away", "off": "a_off", "dfn": "a_def"})
        rated = rated.join(h, on=["game_id", "home"], how="left").join(a, on=["game_id", "away"], how="left")

        own_total = (2 * lg + 0.5 * (pl.col("h_off") + pl.col("a_def") + pl.col("a_off") + pl.col("h_def")))
        rated = rated.with_columns(
            own_total=own_total,
            pred_total=pl.when(pl.col("total_line").is_not_null())
            .then(MARKET_TOTAL_WEIGHT * pl.col("total_line") + (1 - MARKET_TOTAL_WEIGHT) * own_total)
            .otherwise(own_total),
        ).with_columns(
            pred_home_pts=(pl.col("pred_total") + pl.col("pred_margin")) / 2,
            pred_away_pts=(pl.col("pred_total") - pl.col("pred_margin")) / 2,
            pred_win_prob=pl.col("pred_margin").map_elements(
                lambda m: _norm_cdf(m / sigma), return_dtype=pl.Float64),
            edge=pl.col("pred_margin") - pl.col("spread_line"),
        )
        return cls(rated=rated, sigma=sigma, league_points=lg)

    # ------------------------------------------------------------------ slate
    def slate(self, season: int, week: int) -> pl.DataFrame:
        """Every game in one week, played or not, with the engine's call."""
        return (
            self.rated.filter((pl.col("season") == season) & (pl.col("week") == week))
            .with_columns(
                pick=pl.when(pl.col("pred_margin") >= 0).then(pl.col("home")).otherwise(pl.col("away")),
                confidence=pl.max_horizontal("pred_win_prob", 1 - pl.col("pred_win_prob")),
                ats_pick=pl.when(pl.col("spread_line").is_null()).then(None)
                .when(pl.col("edge") > 0).then(pl.col("home")).otherwise(pl.col("away")),
                won=pl.when(~pl.col("played")).then(None)
                .otherwise((pl.col("margin") > 0) == (pl.col("pred_margin") >= 0)),
                ats_result=pl.when(~pl.col("played") | pl.col("spread_line").is_null()).then(None)
                .when(pl.col("margin") == pl.col("spread_line")).then(pl.lit("push"))
                .when((pl.col("margin") - pl.col("spread_line") > 0) == (pl.col("edge") > 0))
                .then(pl.lit("win")).otherwise(pl.lit("loss")),
            )
            .sort("kickoff", "game_id")
        )

    # --------------------------------------------------------------- backtest
    def backtest(self, since: int = 2010) -> dict:
        """Season-by-season record. The ratings are causal: each game is rated
        from earlier games only, given the known starter. The constants are
        not. ``POINTS_PER_EPA`` was fitted on 2010-2025 and ``sigma`` on every
        season from ``SIGMA_FROM``, so treat this as slightly optimistic rather
        than as a clean out-of-sample test."""
        p = self.rated.filter((pl.col("season") >= since) & pl.col("played"))
        p = p.with_columns(
            err=(pl.col("pred_margin") - pl.col("margin")).abs(),
            mkt_err=(pl.col("spread_line") - pl.col("margin")).abs(),
            su=((pl.col("margin") > 0) == (pl.col("pred_margin") >= 0)) & (pl.col("margin") != 0),
            cover=pl.col("margin") - pl.col("spread_line"),
            brier=(pl.col("pred_win_prob") - (pl.col("margin") > 0).cast(pl.Float64)) ** 2,
        ).with_columns(
            ats=pl.when(pl.col("cover") == 0).then(None)
            .otherwise((pl.col("cover") > 0) == (pl.col("edge") > 0)),
            strong=pl.col("edge").abs() >= 3,
        )

        def agg(df: pl.DataFrame) -> pl.DataFrame:
            return df.agg(
                games=pl.len(),
                mae=pl.col("err").mean(),
                market_mae=pl.col("mkt_err").mean(),
                straight_up=pl.col("su").mean(),
                ats_wins=pl.col("ats").sum(),
                ats_n=pl.col("ats").count(),
                strong_wins=pl.col("ats").filter(pl.col("strong")).sum(),
                strong_n=pl.col("ats").filter(pl.col("strong")).count(),
                brier=pl.col("brier").mean(),
            )

        by_season = agg(p.group_by("season")).sort("season")
        total = agg(p.select(pl.all()).group_by(pl.lit(1).alias("_"))).drop("_")

        calib = (
            p.with_columns(bin=(pl.col("pred_win_prob") * 10).floor().clip(0, 9))
            .group_by("bin").agg(pred=pl.col("pred_win_prob").mean(),
                                 actual=(pl.col("margin") > 0).cast(pl.Float64).mean(),
                                 n=pl.len())
            .sort("bin")
        )
        return {
            "model_version": MODEL_VERSION,
            "since": since,
            "sigma": self.sigma,
            "break_even": BREAK_EVEN,
            "total": total.to_dicts()[0],
            "by_season": by_season.to_dicts(),
            "calibration": calib.to_dicts(),
        }

    # ---------------------------------------------------------------- ratings
    def power_ratings(self, season: int, week: int) -> pl.DataFrame:
        """Each team's rating entering ``week``, in points vs an average team."""
        s = self.rated.filter((pl.col("season") == season) & (pl.col("week") <= week))
        long = pl.concat([
            s.select("week", pl.col("home").alias("team"), pl.col("pre_home_elo").alias("elo")),
            s.select("week", pl.col("away").alias("team"), pl.col("pre_away_elo").alias("elo")),
        ])
        latest = long.sort("week").group_by("team").agg(
            elo=pl.col("elo").last(), elo_start=pl.col("elo").first())
        ppe = EloParams().points_per_elo
        return latest.with_columns(
            rating=(pl.col("elo") - 1500) / ppe,
            change=(pl.col("elo") - pl.col("elo_start")) / ppe,
        ).sort("rating", descending=True)


@lru_cache(maxsize=1)
def _qb_values() -> pl.DataFrame:
    """Per-game quarterback values for every season, read once per process."""
    v = qb_game_value()
    # A quarterback can appear twice in a week only via a data quirk; keep the
    # heavier game so the form series has one row per (player, week).
    return (v.sort("dropbacks", descending=True)
            .unique(["player_id", "season", "week"], keep="first")
            .select("player_id", "season", "week", "dropbacks", "epa_per_dropback"))


def fit_points_per_epa(grid=(0, 5, 10, 15, 20, 25, 30, 40), since: int = 2010) -> dict[float, float]:
    """MAE of the predicted margin for each candidate weight, 2010 onward."""
    out = {}
    for ppe in grid:
        r = GameEngine.build(points_per_epa=float(ppe)).rated
        r = r.filter((pl.col("season") >= since) & pl.col("played"))
        out[ppe] = float((r["pred_margin"] - r["margin"]).abs().mean())
    return out


if __name__ == "__main__":
    print(fit_points_per_epa())
