"""Phase 2 acceptance tests.

These fail with NotImplementedError until model/qb.py is written. That is the
point: `pytest tests/test_qb.py` is the progress bar, and it answers "am I done"
without anyone having to look at the code.

The two leakage tests are the phase. Everything else is a contract check.
"""

import polars as pl
import pytest

from model.qb import (
    MIN_DROPBACKS, qb_adjustment, qb_form, qb_game_value, rookie_prior, starting_qbs,
)


# ---------------------------------------------------------------- shaping

@pytest.mark.needs_data
def test_qb_game_value_is_one_row_per_qb_game():
    """A duplicated key here silently multiplies rows in every later join."""
    v = qb_game_value(seasons=range(2020, 2026))
    assert set(v.columns) >= {"player_id", "season", "week", "dropbacks", "epa_per_dropback"}
    assert v.select("player_id", "season", "week").n_unique() == v.height
    assert v["dropbacks"].null_count() == 0


@pytest.mark.needs_data
def test_low_volume_games_have_no_rate():
    """Below MIN_DROPBACKS the rate is noise, so it must be null rather than a
    number downstream will average in without noticing."""
    v = qb_game_value(seasons=range(2020, 2026))
    thin = v.filter(pl.col("dropbacks") < MIN_DROPBACKS)
    assert thin.height > 0, "no thin games found; is the filter doing anything?"
    assert thin["epa_per_dropback"].null_count() == thin.height


# ------------------------------------------------------- THE LESSON

def test_form_ignores_the_current_game(qb_values):
    """THE GUARD. Form entering game N may not depend on game N's result.

    Rewriting the last game's value must leave every form value untouched,
    because no game comes after it to consume that information.
    """
    last = qb_values["week"].max()
    tampered = qb_values.with_columns(
        epa_per_dropback=pl.when(pl.col("week") == last)
        .then(pl.lit(99.0))
        .otherwise(pl.col("epa_per_dropback"))
    )
    before = qb_form(qb_values).sort("player_id", "season", "week")
    after = qb_form(tampered).sort("player_id", "season", "week")
    assert before["form"].equals(after["form"]), (
        "form changed when only the FINAL game changed. The current game is "
        "leaking into its own prediction: check that .shift(1) sits inside the "
        "window, before .over()."
    )


def test_form_does_use_earlier_games(qb_values):
    """The other half. A guard that ignores everything would pass the test above
    and be useless, so prove earlier games still reach it."""
    first = qb_values["week"].min()
    tampered = qb_values.with_columns(
        epa_per_dropback=pl.when(pl.col("week") == first)
        .then(pl.lit(99.0))
        .otherwise(pl.col("epa_per_dropback"))
    )
    before = qb_form(qb_values).sort("player_id", "season", "week")
    after = qb_form(tampered).sort("player_id", "season", "week")
    assert not before["form"].equals(after["form"]), (
        "changing the FIRST game changed nothing. form is not actually using "
        "prior games."
    )


def test_leaky_form_uses_the_current_game(qb_values):
    """The comparison that makes the lesson land: leaky=True must behave the way
    the honest version must not."""
    last = qb_values["week"].max()
    tampered = qb_values.with_columns(
        epa_per_dropback=pl.when(pl.col("week") == last)
        .then(pl.lit(99.0))
        .otherwise(pl.col("epa_per_dropback"))
    )
    before = qb_form(qb_values, leaky=True).sort("player_id", "season", "week")
    after = qb_form(tampered, leaky=True).sort("player_id", "season", "week")
    assert not before["form"].equals(after["form"])


def test_form_does_not_bleed_between_quarterbacks(qb_values):
    """Forget .over("player_id") and one quarterback's history feeds another's
    form. Nothing raises; the numbers are just quietly wrong."""
    out = qb_form(qb_values).sort("player_id", "season", "week")
    for pid in out["player_id"].unique():
        solo = qb_form(qb_values.filter(pl.col("player_id") == pid)).sort("season", "week")
        both = out.filter(pl.col("player_id") == pid).sort("season", "week")
        assert solo["form"].equals(both["form"]), f"{pid}'s form depends on other players"


def test_first_game_of_a_career_has_no_form(qb_values):
    """There is nothing prior to average, so it must be null, not 0.0. Zero is a
    real EPA value meaning 'exactly average', which is a strong claim to make
    about someone who has never played."""
    out = qb_form(qb_values)
    debut = out.sort("season", "week").group_by("player_id").first()
    assert debut["form"].null_count() == debut.height


@pytest.mark.needs_data
@pytest.mark.slow
def test_leaking_looks_far_too_good():
    """The headline result of Phase 2, as an assertion rather than a claim.

    Scored on real games, the leaky feature must correlate with the outcome far
    better than the honest one. If they come out similar, the 'leaky' path is
    not actually leaking and the comparison proves nothing.
    """
    v = qb_game_value(seasons=range(2015, 2026))
    honest = qb_form(v).drop_nulls(["form", "epa_per_dropback"])
    leaky = qb_form(v, leaky=True).drop_nulls(["form", "epa_per_dropback"])
    r_honest = abs(honest.select(pl.corr("form", "epa_per_dropback")).item())
    r_leaky = abs(leaky.select(pl.corr("form", "epa_per_dropback")).item())
    assert r_leaky > r_honest * 1.5, (
        f"leaky r={r_leaky:.3f} vs honest r={r_honest:.3f}. Expected the leaky "
        "version to look dramatically better. Write down both numbers."
    )


# ---------------------------------------------------------------- priors

def test_rookie_prior_is_monotone_in_draft_capital():
    """Only monotonicity is pinned. The shape and the shrinkage are yours."""
    out = rookie_prior(pl.Series("player_id", ["early", "middle", "late"]))
    assert set(out.columns) >= {"player_id", "prior"}
    by_id = dict(zip(out["player_id"], out["prior"]))
    assert by_id["early"] >= by_id["middle"] >= by_id["late"]


# ------------------------------------------------------------ integration

def test_normal_starter_gets_a_near_zero_adjustment(games_with_qbs, qb_values):
    """The adjustment is differential. A team fielding its usual quarterback has
    already had that quarterback priced into its rating game by game, so
    adjusting for him again double-counts."""
    out = qb_adjustment(games_with_qbs, qb_form(qb_values))
    normal = out.filter(pl.col("home_qb_id") == "starter")
    assert normal.height > 0
    assert normal["home_qb_adj"].abs().max() < 0.05


def test_backup_is_penalised_relative_to_the_starter(games_with_qbs, qb_values):
    out = qb_adjustment(games_with_qbs, qb_form(qb_values))
    backup = out.filter(pl.col("home_qb_id") == "backup")
    starter = out.filter(pl.col("home_qb_id") == "starter")
    assert backup["home_qb_adj"].mean() < starter["home_qb_adj"].mean()


# ------------------------------------------------------------------ live

@pytest.mark.needs_data
def test_starting_qbs_returns_one_per_team():
    """Live prediction cannot use schedules.home_qb_id, which is backfilled."""
    s = starting_qbs(2026, 1)
    assert set(s.columns) >= {"team", "player_id"}
    assert s["team"].n_unique() == s.height, "more than one starter for some team"
    assert s.height >= 30
