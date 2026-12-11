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
from model import weather as wx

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
    fc = wx.forecasts(slate)
    games = []
    for g in slate.iter_rows(named=True):
        outdoor = g["roof"] not in ("dome", "closed") and not (g["roof"] is None and g["stadium_id"] not in wx.STADIUMS)
        if g["game_id"] in fc:
            f = fc[g["game_id"]]
            weather = {"wind": _r(f["wind"], 0), "gust": _r(f["gust"], 0), "temp": _r(f["temp"], 0),
                       "precip": f.get("precip"), "source": "forecast"}
        elif g["wind"] is not None or g["temp"] is not None:
            weather = {"wind": g["wind"], "gust": None, "temp": g["temp"], "precip": None, "source": "recorded"}
        else:
            weather = {"indoor": True} if not outdoor else None
        signals = []
        if outdoor and weather and (weather.get("wind") or 0) >= wx.WIND_UNDER_MPH and g["total_line"] is not None:
            res = None
            if g["played"]:
                pts = g["home_score"] + g["away_score"]
                res = "push" if pts == g["total_line"] else ("win" if pts < g["total_line"] else "loss")
            signals.append({"kind": "wind_under", "side": "under", "line": g["total_line"],
                            "text": f"{weather['wind']:.0f} mph wind: lean under {g['total_line']}",
                            "result": res})
        games.append({
            "weather": weather, "signals": signals,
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
        "wind_record": wx.wind_record(eng.rated),
    }


def _reasons(r: dict) -> list[str]:
    """Plain-language drivers behind a prop call, strongest first. Only the
    ones that point the same way as the call are shown."""
    side = 1 if r.get("side") == "over" else -1 if r.get("side") == "under" else 0
    line = r.get("line") or 0
    out: list[tuple[float, str]] = []
    if not side or not line:
        return []
    def add(val, text):
        if val and val * side > 0:
            out.append((abs(val) / max(line, 0.5), text))
    lean = (r.get("pred") or 0) - line
    add(lean, f"recent form averages {r['pred']:.1f}" if r.get("pred") is not None else "")
    add(r.get("xlean") or 0, "the targets and carries he has been getting are worth "
        + ("more" if (r.get("xlean") or 0) > 0 else "less") + " than this line")
    add(r.get("usage") or 0, "his role has been " + ("growing" if (r.get("usage") or 0) > 0 else "shrinking") + " the last few weeks")
    if (r.get("vac") or 0) > 0 and side > 0:
        out.append(((r["vac"]) / max(line, 0.5), "a teammate is ruled out, freeing up opportunity"))
    m = BY_KEY.get(r.get("market"))
    offense = bool(m) and m.group not in ("Defense", "Kicking")
    if not offense:
        r = {**r, "pace": 0, "script": 0}
    add(r.get("pace") or 0, "his team projects to score " + ("more" if (r.get("pace") or 0) > 0 else "less") + " than usual")
    add(r.get("script") or 0, "the expected game script favors " + ("more" if (r.get("script") or 0) > 0 else "fewer") + " of these plays")
    reasons = [t for _, t in sorted(out, reverse=True)[:3] if t]
    if not reasons:
        reasons = ["props like this have gone " + ("over" if side > 0 else "under")
                   + " their line more often than not this season"]
    return reasons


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
            "tier": r.get("tier"), "reasons": _reasons(r),
        })
    return {
        "season": season, "week": week, "model_version": props_mod.MODEL_VERSION,
        "baseline_version": props_mod.BASELINE_VERSION,
        "strong_threshold": props_mod.STRONG, "break_even": props_mod.BREAK_EVEN,
        "rows": rows, "evaluation": eng.evaluate(),
    }
