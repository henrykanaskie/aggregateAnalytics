# Aggregate Analytics

NFL stats, sportsbook lines and two prediction engines behind one dashboard.
The data is [nflverse](https://github.com/nflverse/nflverse-data) (CC BY 4.0),
cached as parquet and read with polars. The backend is FastAPI, the frontend is
React.

| where | what |
|---|---|
| `dashboard/` | the API, the web app and the lines pullers ([README](dashboard/README.md)) |
| `model/` | the game engine (Elo plus the starting quarterback) and the player props engine |
| `nfl/` | reading the cache, teams, the game table, evaluation |
| `data_handling/` | downloading nflverse tables, syncing lines from GitHub |
| `webauth/` | the site password ([README](webauth/README.md)) |
| `.github/workflows/` | scheduled line pulls, stats refresh, tests, deploy |

## Run it

Needs Python 3.12 and Node 22. The cache is about 450 MB.

    pip install -c constraints.txt -e ".[dev,dashboard]"
    CACHE_REPO=henrykanaskie/aggregateAnalytics python scripts/fetch_cache.py
    (cd dashboard/web && npm ci && npm run build)
    SITE_PASSWORD=pick-one uvicorn dashboard.api.app:app --port 8017

`.env.example` lists the optional settings. `pytest` runs the tests; the ones
that need the cache skip without it.

## More

- [DEPLOY.md](DEPLOY.md): how the free hosting and the scheduled jobs fit together
- [LICENSING.md](LICENSING.md): what each data source allows
- [ROADMAP.md](ROADMAP.md): the plan and the reasoning behind it

The game engine picks winners well but does not beat the closing spread, and
the Predictions page says so. None of this is betting advice.
