"""The player props engine.

It does not replace the baseline projection (``dashboard/stats/projection.py``,
recent form times an opponent factor); it corrects it. For each market it learns,
from every earlier graded week of the season, how much to trust three things:

    the line         the market's number, which is hard to beat on its own
    the baseline     our recent-form projection, as a distance from the line
    game context     from the game engine: how many points this player's team
                     is expected to score relative to its norm, and whether it
                     is expected to be trailing (more passing) or leading (more
                     running)

so the projection is ``a*line + b*(baseline - line) + c*line*(ratio - 1) +
d*line*script``, fitted by ridge regression per market on weeks strictly before
the one being predicted. The spread of its errors on those same weeks turns the
projection into an over probability.

    from model.props import PropsEngine
    eng = PropsEngine.build(2026)
    eng.board(2026, 14)       # this week's props, best edges first
    eng.evaluate(2026)        # walk-forward record vs the baseline
"""

from __future__ import annotations

import glob
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import polars as pl

from model.engine import GameEngine
from model.player_features import attach
from nfl.data import scan
from nfl.teams import canonical_team_expr

MODEL_VERSION = "props-v2"
BASELINE_VERSION = "baseline-v2"

ROOT = Path(__file__).resolve().parents[1]
GRADED = ROOT / "data" / "odds" / "graded"
PROP_PRED_PATH = ROOT / "data" / "derived" / "prop_predictions.parquet"

#: Fewer training rows than this for a market and the engine falls back to the
#: baseline rather than fit noise.
MIN_TRAIN = 120

#: Ridge penalty, scaled by the number of training rows. Pulls every
#: coefficient except the line's toward zero, i.e. toward "trust the line".
RIDGE = 0.05

#: An over/under call counts as "strong" when the engine's probability is at
#: least this far from a coin flip.
STRONG = 0.06

#: Confidence tiers, as distance of P(over) from a coin flip. Walk-forward on
#: 2026 weeks 4-13 against closing lines: lean 56.5%, strong 58.3%,
#: elite 60.5%.
TIERS = (("elite", 0.15), ("strong", 0.10), ("lean", STRONG))

#: Break-even win rate at standard -110 pricing.
BREAK_EVEN = 0.5238

#: Markets where a trailing team's extra dropbacks help (+1) or hurt (-1).
_SCRIPT_SIGN = {
    "player_pass_yds": 1, "player_pass_attempts": 1, "player_pass_completions": 1,
    "player_pass_tds": 0, "player_pass_interceptions": 1, "player_pass_longest_completion": 0,
    "player_reception_yds": 1, "player_receptions": 1, "player_reception_longest": 0,
    "player_rush_yds": -1, "player_rush_attempts": -1, "player_rush_longest": 0,
    "player_rush_reception_yds": 0, "player_pass_rush_yds": 1,
}

FEATURES_V1 = ["line", "lean", "pace", "script"]
#: v2 adds what model/player_features.py knows about the player's role.
FEATURES = FEATURES_V1 + ["xlean", "usage", "vac"]


# --------------------------------------------------------------------- data

def _closing(season: int) -> pl.DataFrame:
    """The consensus closing line per (week, player, market)."""
    files = sorted(glob.glob(str(GRADED / f"lines_{season}_*.parquet")))
    if not files:
        return pl.DataFrame(schema={"week": pl.Int64, "player_id": pl.String, "market": pl.String, "close": pl.Float64})
    g = pl.concat([pl.read_parquet(f, columns=["week", "player_id", "market", "consensus"]) for f in files],
                  how="vertical_relaxed")
    return (g.filter(pl.col("player_id").is_not_null() & pl.col("consensus").is_not_null())
            .group_by("week", "player_id", "market").agg(close=pl.col("consensus").first())
            .with_columns(pl.col("week").cast(pl.Int64)))


def _graded(season: int) -> pl.DataFrame:
    """Every baseline prediction with its result, judged against the CLOSING
    line. The baseline logs early in the week, and a third of those lines
    move before kickoff; beating an early line is easier than beating the
    close, and the live board shows the latest line, so the close is the
    honest benchmark."""
    files = sorted(glob.glob(str(GRADED / f"preds_{season}_*.parquet")))
    if not files:
        return pl.DataFrame()
    g = pl.concat([pl.read_parquet(f) for f in files], how="vertical_relaxed")
    g = g.filter((pl.col("model_version") == BASELINE_VERSION)
                 & pl.col("actual").is_not_null() & pl.col("pred").is_not_null())
    g = g.with_columns(pl.col("week").cast(pl.Int64)).join(
        _closing(season), on=["week", "player_id", "market"], how="left")
    return g.with_columns(line=pl.coalesce("close", "line")).drop("close").filter(pl.col("line").is_not_null())


def _player_teams(season: int) -> pl.DataFrame:
    """``player_id, week, team`` from the box scores, plus a forward fill so a
    week with no box score yet (the live week) uses the most recent team."""
    return (
        scan("player_stats_week").filter(pl.col("season") == season)
        .select("player_id", "week", team=canonical_team_expr("team"))
        .unique(["player_id", "week"]).collect()
    )


def _team_for(rows: pl.DataFrame, season: int) -> pl.DataFrame:
    teams = _player_teams(season).sort("week")
    return rows.with_columns(pl.col("week").cast(pl.Int32)).sort("week").join_asof(
        teams.with_columns(pl.col("week").cast(pl.Int32)), on="week", by="player_id",
        strategy="backward", check_sortedness=False,
    )


def _context(engine: GameEngine, season: int) -> pl.DataFrame:
    """Per (game, team): expected points vs the team's own norm, and the
    expected margin from the team's side."""
    r = engine.rated.filter(pl.col("season") == season)
    lg = engine.league_points
    home = r.select("game_id", team=pl.col("home"), pts=pl.col("pred_home_pts"),
                    norm=lg + pl.col("h_off"), margin=pl.col("pred_margin"))
    away = r.select("game_id", team=pl.col("away"), pts=pl.col("pred_away_pts"),
                    norm=lg + pl.col("a_off"), margin=-pl.col("pred_margin"))
    return pl.concat([home, away]).with_columns(
        ratio=(pl.col("pts") / pl.col("norm").clip(10, None)).clip(0.6, 1.5),
    ).select("game_id", "team", "pts", "ratio", "margin")


def _features(rows: pl.DataFrame, ctx: pl.DataFrame) -> pl.DataFrame:
    sign = pl.col("market").replace_strict(_SCRIPT_SIGN, default=0, return_dtype=pl.Float64)
    return rows.join(ctx, on=["game_id", "team"], how="left").with_columns(
        pl.col("ratio").fill_null(1.0), pl.col("margin").fill_null(0.0),
    ).with_columns(
        lean=pl.col("pred") - pl.col("line"),
        pace=pl.col("line") * (pl.col("ratio") - 1.0),
        # Trailing (negative margin) means more passing: flip so a positive
        # feature always means "more of this stat".
        script=pl.col("line") * (-pl.col("margin") / 10.0) * sign,
    )


def _phi(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


@dataclass
class MarketFit:
    coef: np.ndarray
    sd: float
    n: int
    #: Logistic calibration of P(over) on z = (projection - line) / sd. The
    #: intercept is what absorbs skew: on a lopsided stat (sacks, longest
    #: rush) a projected mean above the line still goes under more often.
    a: float = 0.0
    b: float = 1.6


def _logistic(z: np.ndarray, y: np.ndarray, l2: float = 1.0) -> tuple[float, float]:
    """Two-parameter logistic regression by Newton steps, lightly penalised."""
    w = np.zeros(2)
    X = np.column_stack([np.ones_like(z), z])
    for _ in range(25):
        p = 1 / (1 + np.exp(-(X @ w)))
        g = X.T @ (p - y) + l2 * w
        H = (X * (p * (1 - p))[:, None]).T @ X + l2 * np.eye(2)
        w -= np.linalg.solve(H, g)
    return float(w[0]), float(w[1])


def _fit(train: pl.DataFrame) -> MarketFit | None:
    if train.height < MIN_TRAIN:
        return None
    X = train.select(FEATURES).to_numpy().astype(float)
    y = train["actual"].to_numpy().astype(float)
    pen = np.diag([0.0] + [1.0] * (X.shape[1] - 1)) * RIDGE * len(y) * np.var(X, axis=0).clip(1e-6)
    pen[0, 0] = 0.0
    coef = np.linalg.solve(X.T @ X + pen, X.T @ y)
    resid = y - X @ coef
    sd = float(max(resid.std(), 0.5))
    line = train["line"].to_numpy().astype(float)
    live = y != line
    z = ((X @ coef) - line) / sd
    a, b = _logistic(z[live], (y[live] > line[live]).astype(float))
    return MarketFit(coef=coef, sd=sd, n=len(y), a=a, b=b)


def _predict(rows: pl.DataFrame, fits: dict[str, MarketFit | None]) -> pl.DataFrame:
    out_pred, out_p, out_sd = [], [], []
    for r in rows.iter_rows(named=True):
        f = fits.get(r["market"])
        if f is None:
            pred, sd = r["pred"], None
        else:
            x = np.array([r[c] for c in FEATURES], dtype=float)
            pred, sd = float(x @ f.coef), f.sd
        p = None if f is None else 1 / (1 + math.exp(-(f.a + f.b * (pred - r["line"]) / sd)))
        out_pred.append(pred); out_p.append(p); out_sd.append(sd)
    return rows.with_columns(
        engine_pred=pl.Series(out_pred, dtype=pl.Float64),
        engine_p_over=pl.Series(out_p, dtype=pl.Float64),
        engine_sd=pl.Series(out_sd, dtype=pl.Float64),
    )


# ------------------------------------------------------------------- engine

@dataclass
class PropsEngine:
    season: int
    games: GameEngine
    history: pl.DataFrame                 # graded rows with features
    ctx: pl.DataFrame
    _fits: dict[int, dict] = field(default_factory=dict)

    @classmethod
    def build(cls, season: int, week: int | None = None, games: GameEngine | None = None) -> "PropsEngine":
        games = games or GameEngine.build(season, week) if week else (games or GameEngine.build())
        ctx = _context(games, season)
        g = _graded(season)
        hist = attach(_features(_team_for(g, season), ctx), season) if g.height else g
        return cls(season=season, games=games, history=hist, ctx=ctx)

    def fits_before(self, week: int) -> dict[str, MarketFit | None]:
        if self.history.is_empty():
            return {}       # no graded predictions on this host: nothing to fit
        if week not in self._fits:
            train = self.history.filter(pl.col("week") < week)
            self._fits[week] = {m: _fit(train.filter(pl.col("market") == m))
                                for m in self.history["market"].unique().to_list()}
        return self._fits[week]

    # ------------------------------------------------------------- evaluate
    def evaluate(self, start_week: int = 4) -> dict:
        """Walk forward: each week is predicted from a fit on earlier weeks
        only, then graded. Baseline is graded on exactly the same rows."""
        weeks = [] if self.history.is_empty() else \
            sorted(w for w in self.history["week"].unique().to_list() if w >= start_week)
        scored = []
        for w in weeks:
            rows = self.history.filter(pl.col("week") == w)
            scored.append(_predict(rows, self.fits_before(w)))
        s = pl.concat(scored).filter(pl.col("engine_p_over").is_not_null() & (pl.col("actual") != pl.col("line"))) \
            if scored else pl.DataFrame()
        if s.is_empty():
            # The same keys as a full answer, so a reader needs one shape.
            # ``total`` is None: there is no record, which is not a record of 0.
            return {
                "model_version": MODEL_VERSION, "baseline_version": BASELINE_VERSION,
                "tiers": [{"tier": name, "cut": cut, "n": 0, "hit": None} for name, cut in TIERS],
                "break_even": BREAK_EVEN, "strong_threshold": STRONG,
                "total": None, "weeks": [], "markets": [],
            }
        s = s.with_columns(
            over=pl.col("actual") > pl.col("line"),
            eng_side=pl.col("engine_p_over") >= 0.5,
            base_side=pl.col("pred") >= pl.col("line"),
            strong=(pl.col("engine_p_over") - 0.5).abs() >= STRONG,
        ).with_columns(
            eng_hit=pl.col("eng_side") == pl.col("over"),
            base_hit=pl.col("base_side") == pl.col("over"),
            eng_err=(pl.col("engine_pred") - pl.col("actual")).abs(),
            base_err=(pl.col("pred") - pl.col("actual")).abs(),
            line_err=(pl.col("line") - pl.col("actual")).abs(),
        )

        def agg(df):
            return df.agg(
                n=pl.len(),
                engine_hit=pl.col("eng_hit").mean(),
                baseline_hit=pl.col("base_hit").mean(),
                strong_n=pl.col("strong").sum(),
                strong_hit=pl.col("eng_hit").filter(pl.col("strong")).mean(),
                engine_mae=pl.col("eng_err").mean(),
                baseline_mae=pl.col("base_err").mean(),
                line_mae=pl.col("line_err").mean(),
            )

        tiers = []
        for name, cut in TIERS:
            x = s.filter((pl.col("engine_p_over") - 0.5).abs() >= cut)
            tiers.append({"tier": name, "cut": cut, "n": x.height,
                          "hit": float(x["eng_hit"].mean()) if x.height else None})
        return {
            "model_version": MODEL_VERSION,
            "baseline_version": BASELINE_VERSION,
            "tiers": tiers,
            "break_even": BREAK_EVEN,
            "strong_threshold": STRONG,
            "total": agg(s.group_by(pl.lit(1).alias("_"))).drop("_").to_dicts()[0],
            "weeks": agg(s.group_by("week")).sort("week").to_dicts(),
            "markets": agg(s.group_by("market")).sort("n", descending=True).to_dicts(),
        }

    # ---------------------------------------------------------------- board
    def board(self, week: int) -> pl.DataFrame:
        """This week's props: baseline, engine projection, probability, edge.

        Rows come from the baseline's own log for the week (so the two models
        are always compared on the same props), with the line refreshed from
        the newest consensus where one exists.
        """
        if not PROP_PRED_PATH.exists():
            return pl.DataFrame()
        log = (pl.read_parquet(PROP_PRED_PATH)
               .filter((pl.col("season") == self.season) & (pl.col("week") == week)
                       & (pl.col("model_version") == BASELINE_VERSION))
               .sort("logged_at").group_by(["player_id", "market"], maintain_order=True).last())
        if log.height == 0:
            return pl.DataFrame()

        names, fresh = _live_lines(self.season, week)
        rows = log.join(fresh, on=["player_id", "market"], how="left").with_columns(
            line=pl.coalesce("fresh_line", "line"),
        ).filter(pl.col("line").is_not_null() & pl.col("pred").is_not_null())
        rows = attach(_features(_team_for(rows.with_columns(pl.col("week").cast(pl.Int32)), self.season), self.ctx),
                      self.season)
        out = _predict(rows, self.fits_before(week))
        out = out.join(names, on="player_id", how="left").with_columns(
            edge=pl.col("engine_pred") - pl.col("line"),
            side=pl.when(pl.col("engine_p_over").is_null()).then(None)
            .when(pl.col("engine_p_over") >= 0.5).then(pl.lit("over")).otherwise(pl.lit("under")),
            confidence=(pl.col("engine_p_over") - 0.5).abs() * 2,
            agrees=(pl.col("engine_pred") >= pl.col("line")) == (pl.col("pred") >= pl.col("line")),
            tier=_tier_expr(),
        )
        return out.sort("confidence", descending=True, nulls_last=True)


def _tier_expr() -> pl.Expr:
    d = (pl.col("engine_p_over") - 0.5).abs()
    e = pl.lit(None, pl.String)
    for name, cut in reversed(TIERS):
        e = pl.when(d >= cut).then(pl.lit(name)).otherwise(e)
    return e


def _live_lines(season: int, week: int) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Player names/positions and the newest consensus line per prop."""
    try:
        from dashboard.odds.store import latest_props
        lp = latest_props(season, week)
    except Exception:  # noqa: BLE001
        lp = pl.DataFrame()
    if lp.height == 0:
        return (pl.DataFrame(schema={"player_id": pl.String, "player_name": pl.String}),
                pl.DataFrame(schema={"player_id": pl.String, "market": pl.String, "fresh_line": pl.Float64}))
    lp = lp.filter(pl.col("player_id").is_not_null())
    names = lp.group_by("player_id").agg(pl.col("player_name").first())
    fresh = (lp.filter(pl.col("side").is_in(["Over", "Under"]) & pl.col("line").is_not_null())
             .group_by("player_id", "market").agg(fresh_line=pl.col("line").median()))
    return names, fresh


if __name__ == "__main__":
    import json
    e = PropsEngine.build(2026)
    print(json.dumps(e.evaluate()["total"], indent=1))
