"""Kickoff weather for open-air games, and the one game signal that survives
twenty seasons of closing lines: strong wind pushes totals under.

History comes from ``schedules.wind`` (recorded at the game). Upcoming games
use the Open-Meteo forecast for the stadium at kickoff hour: free, no key, and
the only thing sent is a stadium's coordinates. Forecasts are cached in
``data/derived/weather_forecast.json`` for a few hours so a busy page does not
turn into a stream of requests, and any failure simply means "no forecast".
"""

from __future__ import annotations

import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "derived" / "weather_forecast.json"
CACHE_SECONDS = 3 * 3600
TIMEOUT = 6

#: Sustained wind at which the under has hit 56% since 2006 (459 games, every
#: five-year era above break-even). Gusts are shown but not used: the
#: historical record is sustained wind only.
WIND_UNDER_MPH = 15

#: Open-air NFL stadiums (no roof, no retractable roof), by nflverse stadium_id.
STADIUMS: dict[str, tuple[float, float]] = {
    "BAL00": (39.278, -76.623), "BOS00": (42.091, -71.264), "BUF00": (42.774, -78.787),
    "CAR00": (35.226, -80.853), "CHI98": (41.862, -87.617), "CIN00": (39.095, -84.516),
    "CLE00": (41.506, -81.700), "DEN00": (39.744, -105.020), "GNB00": (44.501, -88.062),
    "JAX00": (30.324, -81.637), "KAN00": (39.049, -94.484), "MIA00": (25.958, -80.239),
    "NAS00": (36.166, -86.771), "NYC01": (40.814, -74.074), "PHI00": (39.901, -75.168),
    "PIT00": (40.447, -80.016), "SEA00": (47.595, -122.332), "SFO01": (37.403, -121.970),
    "TAM00": (27.976, -82.503), "WAS00": (38.908, -76.864),
}


def _load_cache() -> dict:
    try:
        return json.loads(CACHE.read_text())
    except (OSError, ValueError):
        return {}


def _fetch(lat: float, lon: float, when: datetime) -> dict | None:
    day = when.strftime("%Y-%m-%d")
    url = ("https://api.open-meteo.com/v1/forecast"
           f"?latitude={lat}&longitude={lon}"
           "&hourly=wind_speed_10m,wind_gusts_10m,temperature_2m,precipitation_probability"
           "&wind_speed_unit=mph&temperature_unit=fahrenheit&timezone=UTC"
           f"&start_date={day}&end_date={day}")
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as r:  # noqa: S310 -- fixed https host
            h = json.load(r)["hourly"]
    except Exception:  # noqa: BLE001 -- no forecast is an answer, not a crash
        return None
    hour = when.strftime("%Y-%m-%dT%H:00")
    if hour not in h["time"]:
        return None
    i = h["time"].index(hour)
    pick = lambda k: h.get(k, [None] * (i + 1))[i]  # noqa: E731
    return {"wind": pick("wind_speed_10m"), "gust": pick("wind_gusts_10m"),
            "temp": pick("temperature_2m"), "precip": pick("precipitation_probability")}


def forecasts(games: pl.DataFrame) -> dict[str, dict]:
    """``game_id -> {wind, gust, temp, precip, source}`` for unplayed open-air
    games kicking off within the forecast window (16 days)."""
    cache = _load_cache()
    now = datetime.now(timezone.utc)
    out: dict[str, dict] = {}
    stale: list[tuple[str, float, float, datetime]] = []
    for g in games.iter_rows(named=True):
        sid, ko = g.get("stadium_id"), g.get("kickoff")
        if g.get("played") or sid not in STADIUMS or ko is None:
            continue
        if not (0 <= (ko - now).total_seconds() <= 16 * 86400):
            continue
        hit = cache.get(g["game_id"])
        if hit and now.timestamp() - hit.get("fetched", 0) < CACHE_SECONDS:
            out[g["game_id"]] = hit
            continue
        if hit:
            out[g["game_id"]] = hit     # better than nothing if the refresh fails
        stale.append((g["game_id"], *STADIUMS[sid], ko))
    if not stale:
        return out
    # All at once: the page waits on this, and one after another a slow service
    # cost sixteen timeouts in a row instead of one.
    with ThreadPoolExecutor(max_workers=len(stale)) as pool:
        fetched = list(pool.map(lambda s: _fetch(*s[1:]), stale))
    fresh = {s[0]: f | {"fetched": now.timestamp(), "source": "forecast"}
             for s, f in zip(stale, fetched) if f is not None}
    if fresh:
        out |= fresh
        cache |= fresh
        try:
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            CACHE.write_text(json.dumps(cache))
        except OSError:
            pass
    return out


def wind_record(games: pl.DataFrame, since: int = 2006) -> dict:
    """The wind-under signal's record on recorded game-time wind."""
    g = games.filter(
        pl.col("played") & (pl.col("season") >= since) & pl.col("total_line").is_not_null()
        & pl.col("wind").is_not_null() & (pl.col("wind") >= WIND_UNDER_MPH)
        & ~pl.col("roof").is_in(["dome", "closed"])
    ).with_columns(pts=(pl.col("home_score") + pl.col("away_score")).cast(pl.Float64))
    g = g.filter(pl.col("pts") != pl.col("total_line")).with_columns(under=pl.col("pts") < pl.col("total_line"))
    era = (g.group_by((pl.col("season") // 5 * 5).alias("era"))
           .agg(n=pl.len(), hit=pl.col("under").mean()).sort("era"))
    return {"threshold_mph": WIND_UNDER_MPH, "since": since, "n": g.height,
            "hit": float(g["under"].mean()) if g.height else None,
            "by_era": era.to_dicts(),
            "avg_points_below_total": float((g["total_line"] - g["pts"]).mean()) if g.height else None}
