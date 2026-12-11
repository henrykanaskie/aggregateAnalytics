"""Payloads for the two prediction engines (model/engine.py, model/props.py).

Building the game engine means a full Elo pass over every season plus a scan of
quarterback box scores, about a second of CPU. The built engines are kept per
data stamp, so a new lines snapshot or a refreshed cache rebuilds them once and
every request in between reuses them.
"""

from __future__ import annotations

import threading
import polars as pl

from model import engine as game_mod
from model import props as props_mod

from .odds.markets import BY_KEY

_LOCK = threading.Lock()
_BUILT: dict[str, object] = {}


def _engines(stamp: tuple, season: int, week: int) -> tuple[game_mod.GameEngine, props_mod.PropsEngine]:
    key = (stamp, season, week)
    with _LOCK:
        if _BUILT.get("key") != key:
            _BUILT.clear()
            game_mod._qb_values.cache_clear()
            games = game_mod.GameEngine.build(season, week)
            _BUILT.update(key=key, games=games,
                          props=props_mod.PropsEngine.build(season, games=games))
        return _BUILT["games"], _BUILT["props"]


def _r(v, n=2):
    return None if v is None else round(float(v), n)


def games_payload(stamp: tuple, season: int, week: int) -> dict:
    eng, _ = _engines(stamp, season, week)
    slate = eng.slate(season, week)
    games = []
    for g in slate.iter_rows(named=True):
        games.append({
            "game_id": g["game_id"], "kickoff": g["kickoff"], "week": g["week"],
            "home": g["home"], "away": g["away"], "neutral": g["neutral"],
            "home_qb": g["home_qb_name"], "away_qb": g["away_qb_name"],
            "home_qb_adj": _r(g["home_qb_adj"]), "away_qb_adj": _r(g["away_qb_adj"]),
            "home_rating": _r((g["pre_home_elo"] - 1500) / 20, 1),
            "away_rating": _r((g["pre_away_elo"] - 1500) / 20, 1),
            "pred_margin": _r(g["pred_margin"], 1), "win_prob": _r(g["pred_win_prob"], 3),
            "pred_home_pts": _r(g["pred_home_pts"], 1), "pred_away_pts": _r(g["pred_away_pts"], 1),
            "pred_total": _r(g["pred_total"], 1),
            "spread_line": g["spread_line"], "total_line": g["total_line"],
            "edge": _r(g["edge"], 1), "pick": g["pick"], "ats_pick": g["ats_pick"],
            "confidence": _r(g["confidence"], 3),
            "played": g["played"], "home_score": g["home_score"], "away_score": g["away_score"],
            "won": g["won"], "ats_result": g["ats_result"],
        })

    season_rows = eng.rated.filter((pl.col("season") == season) & pl.col("played"))
    played_weeks = sorted(season_rows["week"].unique().to_list())
    record = []
    if played_weeks:
        by_week = pl.concat([eng.slate(season, w) for w in played_weeks])
        record = (
            by_week.filter(pl.col("played"))
            .group_by("week").agg(
                games=pl.len(),
                su_wins=pl.col("won").sum(),
                ats_wins=(pl.col("ats_result") == "win").sum(),
                ats_losses=(pl.col("ats_result") == "loss").sum(),
                ats_pushes=(pl.col("ats_result") == "push").sum(),
                mae=(pl.col("pred_margin") - pl.col("margin")).abs().mean(),
                market_mae=(pl.col("spread_line") - pl.col("margin")).abs().mean(),
            ).sort("week").to_dicts()
        )

    power = eng.power_ratings(season, week).to_dicts()
    weeks = (eng.rated.filter(pl.col("season") == season)
             .group_by("week").agg(played=pl.col("played").all(), lines=pl.col("spread_line").is_not_null().any())
             .sort("week").to_dicts())
    return {
        "season": season, "week": week, "model_version": game_mod.MODEL_VERSION,
        "sigma": round(eng.sigma, 2), "games": games, "season_record": record,
        "power": [{"team": p["team"], "rating": round(p["rating"], 1), "change": round(p["change"], 1)}
                  for p in power],
        "backtest": eng.backtest(), "weeks": weeks,
    }


def props_payload(stamp: tuple, season: int, week: int) -> dict:
    games, eng = _engines(stamp, season, week)
    board = eng.board(week)
    wk = games.rated.filter((pl.col("season") == season) & (pl.col("week") == week))
    meta = {g["game_id"]: g for g in wk.select("game_id", "home", "away", "kickoff", "played").iter_rows(named=True)}
    rows = []
    for r in board.iter_rows(named=True):
        m = BY_KEY.get(r["market"])
        g = meta.get(r["game_id"], {})
        opp = None
        if g and r.get("team"):
            opp = g["away"] if r["team"] == g["home"] else g["home"]
        rows.append({
            "opponent": opp, "kickoff": g.get("kickoff"), "played": g.get("played"),
            "player_id": r["player_id"], "player_name": r.get("player_name") or r["player_id"],
            "team": r.get("team"), "game_id": r["game_id"],
            "market": r["market"], "market_label": m.label if m else r["market"],
            "group": m.group if m else None,
            "line": r["line"], "baseline": _r(r["pred"]), "projection": _r(r["engine_pred"]),
            "p_over": _r(r["engine_p_over"], 3), "side": r["side"],
            "confidence": _r(r["confidence"], 3), "edge": _r(r["edge"]),
            "agrees": r["agrees"], "team_pts": _r(r.get("pts"), 1),
            "script": _r(r.get("margin"), 1),
        })
    return {
        "season": season, "week": week, "model_version": props_mod.MODEL_VERSION,
        "baseline_version": props_mod.BASELINE_VERSION,
        "strong_threshold": props_mod.STRONG, "break_even": props_mod.BREAK_EVEN,
        "rows": rows, "evaluation": eng.evaluate(),
    }
