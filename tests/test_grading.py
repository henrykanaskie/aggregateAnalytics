"""Which weeks the weekly grading run picks up. The grade itself needs the
parquet cache; this is the scheduling logic around it, which does not."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import polars as pl
import pytest

from dashboard.odds import grading


@pytest.fixture
def weeks(monkeypatch):
    """Fake the three sources weeks_to_grade consults."""
    def setup(played: set[int], lines: set[int], graded: set[int]):
        monkeypatch.setattr(grading, "played_weeks", lambda season: played)
        monkeypatch.setattr(grading, "weeks_with_lines", lambda season: lines)
        monkeypatch.setattr(grading, "graded_weeks", lambda season: graded)
    return setup


def test_ungraded_weeks_are_picked_up(weeks):
    weeks(played={1, 2, 3}, lines={1, 2, 3}, graded={1})
    assert grading.weeks_to_grade(2026) == [2, 3]


def test_the_newest_week_is_always_regraded(weeks):
    """nflverse revises box scores for days after the games, so last week's
    grade is regraded once even though a file for it already exists."""
    weeks(played={1, 2, 3}, lines={1, 2, 3}, graded={1, 2, 3})
    assert grading.weeks_to_grade(2026) == [3]


def test_weeks_the_archive_never_covered_are_skipped(weeks):
    """Weeks played before the line pulls started can never be graded; asking
    again every Tuesday would just rescan the archive for nothing."""
    weeks(played={1, 2, 3, 4}, lines={3, 4}, graded=set())
    assert grading.weeks_to_grade(2026) == [3, 4]


def test_all_regrades_every_finished_week(weeks):
    weeks(played={1, 2, 3}, lines={1, 2, 3}, graded={1, 2, 3})
    assert grading.weeks_to_grade(2026, regrade_all=True) == [1, 2, 3]


def test_an_explicit_week_wins(weeks):
    weeks(played=set(), lines=set(), graded=set())
    assert grading.weeks_to_grade(2026, week=7) == [7]


def test_nothing_finished_yet_is_not_an_error(weeks, capsys):
    weeks(played=set(), lines={1}, graded=set())
    assert grading.weeks_to_grade(2026) == []
    assert grading.main(["--season", "2026"]) == 0
    assert "nothing finished to grade yet" in capsys.readouterr().out


def test_one_bad_week_does_not_cost_the_others(weeks, monkeypatch, capsys):
    weeks(played={1, 2}, lines={1, 2}, graded=set())
    graded = pl.DataFrame({"game_id": ["a"], "book": ["draftkings"]})

    def grade_week(season, week, *a, **k):
        if week == 1:
            raise RuntimeError("boom")
        return graded

    monkeypatch.setattr(grading, "grade_week", grade_week)
    assert grading.main(["--season", "2026"]) == 1        # reported, not swallowed
    assert "wk02: 1 rows" in capsys.readouterr().out       # week 2 still graded


def test_a_signal_opens_to_the_lines_behind_its_rate(monkeypatch):
    """The drill-down and the summary count the same lines the same way."""
    rows = [
        {"season": 2026, "week": 1, "game_id": "g", "book": "dk", "market": "m", "player_id": str(i), "player_name": f"P{i}",
         "team": "T", "kind": "ou", "line": 10.0, "open_line": o, "moved": 10.0 - o, "actual": a, "result": r,
         "error": a - 10.0, "abs_error": abs(a - 10.0), "l5_rate": 0.8, "l10_rate": l10, "form_n": 10}
        for i, (l10, o, a, r) in enumerate([(0.8, 9.5, 12.0, "over"), (0.7, 10.5, 8.0, "under"), (0.9, 10.0, 11.0, "over"), (0.5, 9.0, 12.0, "over")])
    ]
    df = pl.DataFrame(rows)
    monkeypatch.setattr(grading, "graded_lines", lambda season=None: df)
    monkeypatch.setattr(grading, "graded_preds", lambda season=None: pl.DataFrame())
    s = {x["id"]: x for x in grading.summary()["signals"] + grading.summary()["movement"]}
    for sid in ("l10_over", "moved_toward"):
        d = grading.signal_lines(sid)
        assert d["n"] == s[sid]["n"] and d["hits"] / d["n"] == pytest.approx(s[sid]["hit_rate"])
    assert (grading.signal_lines("l10_over")["n"], grading.signal_lines("l10_over")["hits"]) == (3, 2)
    assert grading.signal_lines("nope") is None


# --- kickoff cutoffs ----------------------------------------------------------------

KICK = datetime(2026, 9, 13, 17, 0, tzinfo=timezone.utc)


def _kicks(*games) -> pl.DataFrame:
    return pl.DataFrame({"game_id": list(games), "kickoff": [KICK] * len(games)},
                        schema={"game_id": pl.String, "kickoff": pl.Datetime("us", "UTC")})


def test_the_closing_line_is_the_last_one_before_kickoff(tmp_path, monkeypatch):
    from dashboard.odds import store
    monkeypatch.setattr(store, "PROPS_DIR", tmp_path)

    def snap(hours: float, **lines):
        at = KICK + timedelta(hours=hours)
        store.write_props([{"pulled_at": at, "source": "espn", "book": "draftkings", "season": 2026, "week": 1,
                            "game_id": g, "commence_time": "2026-09-13T17:00Z", "market": "player_receptions",
                            "player_name": "P", "player_id": "p", "side": "Over", "line": ln}
                           for g, ln in lines.items()], "espn", at)

    snap(-48, known=4.5, unlisted=4.5)
    snap(-2, known=5.5, unlisted=5.5)
    snap(0, known=6.5, unlisted=6.5)      # at kickoff is already too late
    snap(3, known=9.5, unlisted=9.5, live_only=9.5)
    got = store.closing_props(2026, 1, _kicks("known", "live_only"))
    # A game the schedule does not list falls back to the feed's start time.
    assert dict(zip(got["game_id"], got["line"])) == {"known": 5.5, "unlisted": 5.5}
    assert set(got.columns) == set(store.PROP_SCHEMA)
    # What the live pages show is unchanged: the newest row, whenever it came.
    assert set(store.latest_props(2026, 1)["line"]) == {9.5}


def test_a_prediction_logged_after_kickoff_is_dropped():
    from dashboard.predictions import before_kickoff
    naive = KICK.replace(tzinfo=None)
    df = pl.DataFrame({"game_id": ["g", "g", "g", "unlisted"], "pred": [1.0, 2.0, 3.0, 4.0],
                       "logged_at": [naive - timedelta(hours=1), naive, naive + timedelta(hours=5), naive]})
    kept = before_kickoff(df, _kicks("g"))
    assert kept["pred"].to_list() == [1.0, 4.0] and kept.columns == df.columns


def test_the_prediction_log_reads_without_a_schedule(monkeypatch):
    from dashboard import predictions

    def missing():
        raise FileNotFoundError("schedules")

    monkeypatch.setattr(predictions, "kickoffs", missing)
    df = pl.DataFrame({"game_id": ["g"], "logged_at": [KICK.replace(tzinfo=None)]})
    assert predictions.before_kickoff(df).equals(df)


def test_the_baseline_refuses_games_that_have_started(tmp_path, monkeypatch):
    from dashboard.stats import projection
    log = tmp_path / "prop_predictions.parquet"
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(projection, "PROP_PRED_PATH", log)
    monkeypatch.setattr(projection, "kickoffs", lambda season: pl.DataFrame(
        {"game_id": ["later", "started", "unknown"], "kickoff": [now + timedelta(hours=1), now - timedelta(hours=1), None]},
        schema={"game_id": pl.String, "kickoff": pl.Datetime("us", "UTC")}))
    rows = [{"game_id": g, "player_id": g, "market": "player_receptions", "kind": "ou", "consensus": 4.5,
             "proj": {"value": 5.0, "p_over": 0.6, "n": 5, "factor": 1.0, "sd": 1.0}}
            for g in ("later", "started", "unknown", "not on the schedule")]
    assert projection.log_baseline(rows, 2026, 1) == 1
    assert pl.read_parquet(log)["game_id"].to_list() == ["later"]


@pytest.mark.needs_data
def test_a_projection_ignores_the_week_it_projects_and_later():
    """Run after the fact, it must say what it would have said at the time."""
    from dashboard.stats import gamelog
    from nfl.data import scan
    pid = (scan("player_stats_week").filter((pl.col("season") == 2025) & (pl.col("week") <= 10) & (pl.col("receptions") > 0))
           .group_by("player_id").len().sort("len", "player_id", descending=True).collect()["player_id"][0])
    got = gamelog.recent_values([pid], ["receptions"], [2024, 2025], before=(2025, 8))[pid]
    keys = list(zip(got["_season"], got["_week"]))
    assert keys and max(keys) < (2025, 8)
    full = gamelog.recent_longest([pid], [2025])[pid]["long_reception"]
    early = gamelog.recent_longest([pid], [2025], before=(2025, 8))[pid]["long_reception"]
    assert early == full[:len(early)] and len(early) < len(full)
