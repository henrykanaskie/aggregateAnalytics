"""The quarterback layer.

THE RULE, WHICH GOVERNS EVERY FUNCTION BELOW
--------------------------------------------
    Every feature for game G must be computable from data available before
    G kicks off.

Team ratings implicitly assume continuity of personnel. The starting
quarterback is the one position where that assumption breaks hard enough to
move a line by a touchdown, which is why this is the largest known upgrade to a
vanilla NFL Elo. It is also the easiest place in the project to build something
that backtests brilliantly and is worthless, because the obvious join leaks.

WHAT YOU CANNOT GUESS FROM THE CODE
-----------------------------------
``player_stats_week`` carries what you need:

    player_id, season, week      GSIS ids, matching schedules.home_qb_id
    attempts, sacks_suffered     dropbacks = attempts + sacks_suffered
    passing_epa, rushing_epa     the two EPA components a QB generates

Verified against the cache: ``sacks_suffered`` is 0% null in every era back to
1999, and ``(player_id, season, week)`` is unique across all 17,713 QB-games,
so a left join onto the game spine cannot fan out.

``schedules.home_qb_id`` / ``away_qb_id`` are GSIS and every one of the 118
distinct starters from 2020 onward resolves in ``player_stats_week``. But 13.8%
of them are null on 2020+, and they are backfilled after the fact, so they are
fine for a backtest and wrong for live prediction. See :func:`starting_qbs`.

``draft_picks`` has ``gsis_id`` (1.3% null on 2010+), ``round`` and ``pick``.
``players`` carries ``draft_round`` and ``draft_pick`` directly. Check which is
more complete for your seasons before committing to one.

ORDER OF WORK
-------------
Do :func:`qb_form` with ``leaky=True`` first and score it. It will look
spectacular. Then set ``leaky=False`` and watch most of the gain evaporate.
That comparison is the point of this phase; ``tests/test_qb.py`` asserts it.
"""

from __future__ import annotations

from pathlib import Path

import polars as pl

from nfl.data import scan
from nfl.teams import canonical_team_expr

#: Minimum dropbacks for a game to say anything about a quarterback. Below this
#: the per-dropback rate is mostly noise from garbage time or an injury exit.
MIN_DROPBACKS = 10


def qb_game_value(seasons: range | list[int] | None = None) -> pl.DataFrame:
    """Per-game quarterback value: EPA per dropback.
    `epa_per_dropback` is null where ``dropbacks < MIN_DROPBACKS`` rather than
    a noisy number, so downstream can decide what to do with an unknown instead
    of averaging in garbage.
    """
    

    player_weekly = scan("player_stats_week") # 1999 - 2025
    qb = (player_weekly.filter(pl.col("attempts") > 2)
          .select("player_id", "season", "week", "season_type", "team","attempts", "sacks_suffered", "carries", "passing_epa", "rushing_epa",))
    qb = (
        qb.with_columns(
            dropbacks=pl.col("attempts") + pl.col("sacks_suffered"),total_plays=pl.col("attempts") + pl.col("sacks_suffered") + pl.col("carries").fill_null(0), 
            total_epa=pl.col("passing_epa").fill_null(0.0) + pl.col("rushing_epa").fill_null(0.0)
          )
        .with_columns(
            epa_per_dropback=pl.when(pl.col("dropbacks") >= MIN_DROPBACKS)
            .then(pl.col("total_epa").fill_null(0.0) / pl.col ("dropbacks")), 
            epa_per_play= pl.col("total_epa") / pl.col("total_plays"),
          )
        )
    
    if seasons is not None:
      qb = qb.filter(pl.col("season").is_in(list(seasons)))

    return qb.collect()


def qb_form(
    values: pl.DataFrame, *, half_life: float = 8.0, leaky: bool = False,
    value_col: str = "epa_per_dropback",
) -> pl.DataFrame:
    """Rolling estimate of a quarterback's form ENTERING each game.
    """
    qb = values.sort("player_id", "season", "week", descending=False, nulls_last=True)
    form = pl.col(value_col).ewm_mean(half_life=half_life, ignore_nulls=True)
    if not leaky:
        form = form.shift(1)
    qb = qb.with_columns(form=form.over("player_id"))
    return qb

#: What a quarterback the model knows nothing about is worth, in EPA per
#: dropback. Undrafted or unknown passers who end up starting have historically
#: been well below average.
REPLACEMENT_EPA = -0.15

#: A team's usual starter with no usable history (a week-1 veteran signing,
#: a fixture id) is assumed to be a roughly average starter.
DEFAULT_STARTER_EPA = 0.05

#: Games of evidence at which observed form and the prior carry equal weight.
SHRINK_GAMES = 4.0

#: Rookie prior by draft slot: pick 1 sits here, pick 260 near replacement.
_PRIOR_TOP, _PRIOR_FLOOR = -0.02, REPLACEMENT_EPA


def _draft_slots() -> pl.DataFrame:
    """``player_id | pick`` from the cached draft table; empty if uncached."""
    try:
        return (
            scan("draft_picks")
            .select(pl.col("gsis_id").alias("player_id"), pl.col("pick").cast(pl.Float64))
            .drop_nulls()
            .unique("player_id", keep="first")
            .collect()
        )
    except Exception:  # noqa: BLE001 -- no cache means no draft capital, not a crash
        return pl.DataFrame(schema={"player_id": pl.String, "pick": pl.Float64})


def rookie_prior(player_ids: pl.Series) -> pl.DataFrame:
    """Prior EPA per dropback for a quarterback with no NFL games yet.

    Draft capital is the market's own estimate before anyone has seen a snap.
    The prior decays log-linearly from pick 1 to the end of the draft; anyone
    the draft table does not know (undrafted, or an id it cannot resolve) gets
    replacement level. Monotone in pick by construction.
    """
    ids = pl.DataFrame({"player_id": player_ids.cast(pl.String)}).unique(maintain_order=True)
    span = _PRIOR_TOP - _PRIOR_FLOOR
    return (
        ids.join(_draft_slots(), on="player_id", how="left")
        .with_columns(
            prior=pl.when(pl.col("pick").is_null())
            .then(pl.lit(REPLACEMENT_EPA))
            .otherwise(
                _PRIOR_TOP - span * (pl.col("pick").clip(1, 260).log() / pl.lit(260.0).log())
            )
        )
        .select("player_id", "prior")
    )


def _knowledge(form: pl.DataFrame, value_col: str = "epa_per_dropback") -> pl.DataFrame:
    """What was known about each quarterback after each of his games.

    ``form`` is the honest *entering* form. The state after game N also folds in
    game N itself, which is fine because it is only ever read for games after N.
    """
    df = form.sort("player_id", "season", "week")
    if value_col in df.columns:
        after = pl.col(value_col).ewm_mean(half_life=8.0, ignore_nulls=True).over("player_id")
        n = pl.col(value_col).is_not_null().cum_sum().over("player_id")
    else:
        after = pl.col("form")
        n = pl.int_range(1, pl.len() + 1).over("player_id")
    return (
        df.with_columns(known=after, n_games=n.cast(pl.Float64),
                        key=pl.col("season").cast(pl.Int64) * 100 + pl.col("week"))
        .select("player_id", "key", "known", "n_games")
        .sort("key")
    )


def _value_at(slots: pl.DataFrame, know: pl.DataFrame, id_col: str, *, baseline: bool) -> pl.Series:
    """Shrunk EPA/dropback for the quarterback in ``id_col`` as of each slot's
    ``key``, using only games strictly before it."""
    joined = slots.select(pl.col(id_col).alias("player_id"), "key", "_row").sort("key").join_asof(
        know, on="key", by="player_id", strategy="backward", allow_exact_matches=False, check_sortedness=False,
    )
    priors = rookie_prior(joined["player_id"].drop_nulls())
    fallback = pl.lit(DEFAULT_STARTER_EPA) if baseline else pl.col("prior").fill_null(REPLACEMENT_EPA)
    joined = joined.join(priors, on="player_id", how="left").with_columns(
        prior_v=fallback,
    ).with_columns(
        value=pl.when(pl.col("known").is_null())
        .then(pl.col("prior_v"))
        .otherwise(
            (pl.col("known") * pl.col("n_games") + pl.col("prior_v") * SHRINK_GAMES)
            / (pl.col("n_games") + SHRINK_GAMES)
        )
    )
    return joined.sort("_row")["value"]


def qb_adjustment(
    games: pl.DataFrame, form: pl.DataFrame, *, points_per_epa: float = 1.0
) -> pl.DataFrame:
    """Rating adjustment for who is actually starting, per game.

    Differential against the team's baseline starter: the quarterback with the
    most starts for that team earlier in the same season (ties go to the most
    recent). With no earlier start, this game's starter is the baseline, so the
    adjustment is zero. A team fielding its usual quarterback therefore gets
    exactly 0 and only a change of starter moves the rating.

    Adjustments are in EPA per dropback times ``points_per_epa``.
    """
    g = games.with_row_index("_row").with_columns(
        key=pl.col("season").cast(pl.Int64) * 100 + pl.col("week")
    )
    long = pl.concat([
        g.select("_row", "season", "key", pl.col("home").alias("team"),
                 pl.col("home_qb_id").alias("qb"), pl.lit("home").alias("side")),
        g.select("_row", "season", "key", pl.col("away").alias("team"),
                 pl.col("away_qb_id").alias("qb"), pl.lit("away").alias("side")),
    ]).sort("key", "_row")

    # Count prior starts per (team, season, qb) strictly before each game.
    starts = long.filter(pl.col("qb").is_not_null()).select("team", "season", "key", "qb")
    rows = []
    for (team, season), grp in starts.partition_by(["team", "season"], as_dict=True).items():
        tally: dict[str, int] = {}
        last: dict[str, int] = {}
        for key, qb in zip(grp["key"].to_list(), grp["qb"].to_list()):
            base = max(tally, key=lambda q: (tally[q], last[q])) if tally else None
            rows.append((team, season, key, base))
            tally[qb] = tally.get(qb, 0) + 1
            last[qb] = key
    base_df = pl.DataFrame(rows, schema={"team": pl.String, "season": long["season"].dtype,
                                         "key": pl.Int64, "baseline": pl.String}, orient="row")
    long = (long.join(base_df.unique(["team", "season", "key"]), on=["team", "season", "key"], how="left")
            .with_columns(baseline=pl.coalesce("baseline", "qb"))
            .with_row_index("_lrow"))

    know = _knowledge(form)
    slots = long.select(pl.col("_lrow").alias("_row"), "key", "qb", "baseline")
    v_qb = _value_at(slots, know, "qb", baseline=False)
    v_base = _value_at(slots, know, "baseline", baseline=True)
    long = long.with_columns(
        adj=pl.when(pl.col("qb").is_null() | (pl.col("qb") == pl.col("baseline")))
        .then(0.0)
        .otherwise((v_qb - v_base) * points_per_epa)
    )
    adj = long.pivot(on="side", index="_row", values="adj")
    return (
        g.join(adj.rename({"home": "home_qb_adj", "away": "away_qb_adj"}), on="_row", how="left")
        .with_columns(qb_adj_diff=pl.col("home_qb_adj") - pl.col("away_qb_adj"))
        .drop("_row", "key")
    )


def _latest_stat_starters(season: int, before_key: int) -> pl.DataFrame:
    """Each team's quarterback with the most dropbacks in its most recent game
    of ``season`` strictly before ``before_key``."""
    qb = (
        scan("player_stats_week")
        .filter((pl.col("season") == season) & (pl.col("season") * 100 + pl.col("week") < before_key))
        .filter(pl.col("attempts").fill_null(0) > 0)
        .with_columns(team=canonical_team_expr("team"),
                      dropbacks=pl.col("attempts") + pl.col("sacks_suffered").fill_null(0))
        .select("team", "week", "player_id", "player_display_name", "dropbacks")
        .collect()
    )
    if qb.height == 0:
        return pl.DataFrame(schema={"team": pl.String, "player_id": pl.String,
                                    "player_name": pl.String, "source": pl.String})
    last = qb.filter(pl.col("week") == pl.col("week").max().over("team"))
    return (
        last.sort("dropbacks", descending=True).unique("team", keep="first")
        .select("team", "player_id", pl.col("player_display_name").alias("player_name"),
                source=pl.lit("last start"))
    )


def _ruled_out(season: int, week: int) -> set[str]:
    """Quarterback ids listed Out or Doubtful for this week, from both the
    nflverse cache and the live ESPN injury pull."""
    frames = []
    try:
        frames.append(scan("injuries").filter((pl.col("season") == season) & (pl.col("week") == week))
                      .select("gsis_id", "report_status").collect())
    except Exception:  # noqa: BLE001
        pass
    live = Path(__file__).resolve().parents[1] / "data" / "odds" / "injuries.parquet"
    if live.exists():
        frames.append(pl.read_parquet(live)
                      .filter((pl.col("season") == season) & (pl.col("week") == week))
                      .select("gsis_id", "report_status"))
    if not frames:
        return set()
    inj = pl.concat(frames, how="vertical_relaxed")
    return set(inj.filter(pl.col("report_status").is_in(["Out", "Doubtful"]))["gsis_id"]
               .drop_nulls().to_list())


def starting_qbs(season: int, week: int, asof: str | None = None) -> pl.DataFrame:
    """Who is starting, using only information available before kickoff.

    Order of evidence:
      1. the team's quarterback in its most recent game this season (the best
         live signal once a season is under way);
      2. otherwise the newest depth chart snapshot at or before ``asof``
         (default: the week's first kickoff);
    then anyone listed Out or Doubtful for this week is swapped for the next
    man on the depth chart, or the team's next most-used passer.
    """
    from nfl.depth import load_depth_charts
    from nfl.games import load_games

    games = load_games(seasons=[season]).filter(pl.col("week") == week)
    if asof is not None:
        cutoff = pl.Series([asof]).str.to_datetime(time_zone="UTC")[0]
    elif games.height and games["kickoff"].drop_nulls().len():
        cutoff = games["kickoff"].min()
    else:
        cutoff = None

    key = season * 100 + week
    by_stats = _latest_stat_starters(season, key)

    depth = load_depth_charts(seasons=[season], position="QB")
    if depth.height and depth["asof"].drop_nulls().len():
        if cutoff is not None:
            depth = depth.filter(pl.col("asof") <= cutoff.replace(tzinfo=None))
        depth = depth.filter(pl.col("asof") == pl.col("asof").max().over("team"))
    else:
        depth = depth.filter(pl.col("week") == week)
    depth = depth.sort("team", "rank")
    by_depth = (depth.filter(pl.col("rank") == 1).unique("team", keep="first")
                .select("team", pl.col("gsis_id").alias("player_id"), "player_name",
                        source=pl.lit("depth chart")))

    out = pl.concat([by_stats, by_depth.filter(~pl.col("team").is_in(by_stats["team"].implode()))])

    out_ids = _ruled_out(season, week)
    if out_ids:
        repl = []
        for row in out.iter_rows(named=True):
            if row["player_id"] not in out_ids:
                repl.append(row)
                continue
            alt = depth.filter((pl.col("team") == row["team"]) & ~pl.col("gsis_id").is_in(list(out_ids)))
            if alt.height:
                a = alt.row(0, named=True)
                repl.append({"team": row["team"], "player_id": a["gsis_id"],
                             "player_name": a["player_name"], "source": "injury swap"})
            else:
                repl.append(row)
        out = pl.DataFrame(repl, schema=out.schema)
    return out.unique("team", keep="first").sort("team")
