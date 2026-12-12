"""Player-level features for the props engine, all as of before the game.

* ``xlean``  expected stat minus the line. nflverse's ff_opportunity scores
  every target, carry and dropback by what an average player gets from that
  opportunity; a recency-weighted average of those expected values is a less
  noisy read of a player's role than what he actually produced.
* ``usage``  short-term minus long-term share of team targets (receiving
  markets) or carries (rushing markets), times the line: a role that is
  growing or shrinking before the line catches up.
* ``vac``    the share of team targets / carries belonging to teammates ruled
  Out or Doubtful this week, times the line: opportunity left on the table.
* ``moved``  how far the line has moved since it opened. The market's own
  information, used by the engine to decide how much to trust it.
"""

from __future__ import annotations

import glob
from pathlib import Path

import polars as pl

from nfl.data import scan
from nfl.teams import canonical_team_expr

ROOT = Path(__file__).resolve().parents[1]
GRADED = ROOT / "data" / "odds" / "graded"
LIVE_INJURIES = ROOT / "data" / "odds" / "injuries.parquet"

#: Market -> (expected-stat expression parts, usage family).
_X = {
    "player_reception_yds": (["rec_yards_gained_exp"], "tgt"),
    "player_receptions": (["receptions_exp"], "tgt"),
    "player_rush_yds": (["rush_yards_gained_exp"], "car"),
    "player_rush_attempts": (["rush_attempt"], "car"),
    "player_rush_reception_yds": (["rush_yards_gained_exp", "rec_yards_gained_exp"], "both"),
    "player_pass_yds": (["pass_yards_gained_exp"], None),
    "player_pass_completions": (["pass_completions_exp"], None),
    "player_pass_attempts": (["pass_attempt"], None),
    "player_pass_tds": (["pass_touchdown_exp"], None),
    "player_pass_interceptions": (["pass_interception_exp"], None),
    "player_pass_rush_yds": (["pass_yards_gained_exp", "rush_yards_gained_exp"], None),
}
_XCOLS = sorted({c for parts, _ in _X.values() for c in parts})
HALF_LIFE = 4.0


def _key(season: pl.Expr | int, week: pl.Expr) -> pl.Expr:
    return pl.lit(season, pl.Int64) * 100 + week.cast(pl.Int64) if isinstance(season, int) \
        else season.cast(pl.Int64) * 100 + week.cast(pl.Int64)


def _opportunity(season: int) -> pl.DataFrame:
    """Per player-game state AFTER each game (read only for later games):
    expected-stat forms and short/long usage shares."""
    cols = ["season", "week", "player_id", "posteam"] + _XCOLS + [
        "rec_attempt", "rec_attempt_team", "rush_attempt_team"]
    o = (scan("ff_opportunity").filter(pl.col("season").is_in([season - 1, season]))
         .select(cols).collect()
         .with_columns(pl.col(c).cast(pl.Float64) for c in _XCOLS + ["rec_attempt", "rec_attempt_team", "rush_attempt_team"])
         .with_columns(
             tgt_share=pl.col("rec_attempt") / pl.col("rec_attempt_team").clip(1, None),
             car_share=pl.col("rush_attempt") / pl.col("rush_attempt_team").clip(1, None),
             key=_key(pl.col("season"), pl.col("week")),
         )
         .unique(["player_id", "key"]).sort("player_id", "key"))
    ew = dict(half_life=HALF_LIFE, ignore_nulls=True)
    return o.with_columns(
        *[pl.col(c).ewm_mean(**ew).over("player_id").alias(f"x_{c}") for c in _XCOLS],
        tgt_short=pl.col("tgt_share").ewm_mean(half_life=1.5, ignore_nulls=True).over("player_id"),
        tgt_long=pl.col("tgt_share").ewm_mean(half_life=8.0, ignore_nulls=True).over("player_id"),
        car_short=pl.col("car_share").ewm_mean(half_life=1.5, ignore_nulls=True).over("player_id"),
        car_long=pl.col("car_share").ewm_mean(half_life=8.0, ignore_nulls=True).over("player_id"),
    ).select("player_id", "key", *[f"x_{c}" for c in _XCOLS],
             "tgt_short", "tgt_long", "car_short", "car_long")


def _injured(season: int) -> pl.DataFrame:
    frames = []
    try:
        frames.append(scan("injuries").filter(pl.col("season") == season)
                      .select("week", "team", "gsis_id", "report_status").collect())
    except Exception:  # noqa: BLE001
        pass
    if LIVE_INJURIES.exists():
        frames.append(pl.read_parquet(LIVE_INJURIES).filter(pl.col("season") == season)
                      .select("week", "team", "gsis_id", "report_status"))
    if not frames:
        return pl.DataFrame(schema={"week": pl.Int32, "team": pl.String, "player_id": pl.String})
    return (pl.concat(frames, how="vertical_relaxed")
            .filter(pl.col("report_status").is_in(["Out", "Doubtful"]) & pl.col("gsis_id").is_not_null())
            .select(pl.col("week").cast(pl.Int32), team=canonical_team_expr("team"),
                    player_id=pl.col("gsis_id"))
            .unique())


def _movement(season: int) -> pl.DataFrame:
    files = sorted(glob.glob(str(GRADED / f"lines_{season}_*.parquet")))
    if not files:
        return pl.DataFrame(schema={"week": pl.Int32, "player_id": pl.String, "market": pl.String, "moved": pl.Float64})
    g = pl.concat([pl.read_parquet(f, columns=["week", "player_id", "market", "moved"]) for f in files],
                  how="vertical_relaxed")
    return (g.filter(pl.col("player_id").is_not_null())
            .group_by("week", "player_id", "market").agg(moved=pl.col("moved").mean())
            .with_columns(pl.col("week").cast(pl.Int32)))


FEATURES_V2 = ["xlean", "usage", "vac", "moved"]


def attach(rows: pl.DataFrame, season: int, live_moved: pl.DataFrame | None = None) -> pl.DataFrame:
    """Add FEATURES_V2 to ``rows`` (player_id, week, market, team, line).
    Missing values become 0, i.e. "no information beyond v1"."""
    rows = rows.with_columns(pl.col("week").cast(pl.Int32), _key=_key(season, pl.col("week")))
    opp = _opportunity(season)
    r = rows.sort("_key").join_asof(opp, left_on="_key", right_on="key", by="player_id",
                                    strategy="backward", allow_exact_matches=False,
                                    check_sortedness=False)

    # Expected stat for the market, from the parts it is made of.
    xs = pl.lit(None, pl.Float64)
    for market, (parts, _) in _X.items():
        expr = pl.sum_horizontal([pl.col(f"x_{c}") for c in parts])
        xs = pl.when(pl.col("market") == market).then(expr).otherwise(xs)
    fam = pl.col("market").replace_strict({m: f for m, (_, f) in _X.items()}, default=None,
                                          return_dtype=pl.String)
    trend = (pl.when(fam == "tgt").then(pl.col("tgt_short") - pl.col("tgt_long"))
             .when(fam == "car").then(pl.col("car_short") - pl.col("car_long"))
             .when(fam == "both").then(pl.col("tgt_short") - pl.col("tgt_long") + pl.col("car_short") - pl.col("car_long"))
             .otherwise(None))
    # Capped at the size of the line: a stale role (a starter now on the bench)
    # can put the expected stat far off, and one such row should not steer a fit.
    r = r.with_columns(xlean=(xs - pl.col("line")).clip(-pl.col("line"), pl.col("line")),
                       usage=trend * pl.col("line"), _fam=fam)

    # Vacated opportunity: teammates out this week, at their share entering it.
    inj = _injured(season)
    if inj.height:
        inj_state = (inj.with_columns(_key=_key(season, pl.col("week"))).sort("_key")
                     .join_asof(opp.select("player_id", "key", "tgt_long", "car_long"),
                                left_on="_key", right_on="key", by="player_id",
                                strategy="backward", allow_exact_matches=False, check_sortedness=False)
                     .group_by("week", "team").agg(vac_tgt=pl.col("tgt_long").fill_null(0).sum(),
                                                   vac_car=pl.col("car_long").fill_null(0).sum()))
        r = r.join(inj_state, on=["week", "team"], how="left")
    else:
        r = r.with_columns(vac_tgt=pl.lit(None, pl.Float64), vac_car=pl.lit(None, pl.Float64))
    vac = (pl.when(pl.col("_fam") == "tgt").then(pl.col("vac_tgt"))
           .when(pl.col("_fam") == "car").then(pl.col("vac_car"))
           .when(pl.col("_fam") == "both").then(pl.col("vac_tgt") + pl.col("vac_car"))
           .otherwise(None))
    r = r.with_columns(vac=vac.clip(0, 0.6) * pl.col("line"))

    mv = live_moved if live_moved is not None else _movement(season)
    r = r.join(mv, on=["week", "player_id", "market"], how="left")
    drop = [c for c in r.columns if c.startswith("x_") or c in (
        "tgt_short", "tgt_long", "car_short", "car_long", "_fam", "_key", "key", "vac_tgt", "vac_car")]
    return r.drop(drop).with_columns(pl.col(c).fill_null(0.0).fill_nan(0.0) for c in FEATURES_V2)
