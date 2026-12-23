# Track record

**There is no `predictions.csv` here yet.** Nothing has been exported and
committed, so there is no public record to point at so far. The season tiles on
the site's Predictions page are reconstructed, not logged: today's engine run
back over weeks that have already been played, with the quarterbacks who
actually started.

Once it exists, `predictions.csv` is the git-tracked copy of `data/predictions.parquet`,
re-exported in full every time a slate is logged. It is append-only by
convention: a row is never edited or removed, and a game logged twice is
scored on its **earliest** `logged_at`.

Commit this file before kickoff. The commit is the timestamp a stranger can
check; the parquet on one laptop is not.

Regenerate without predicting anything:

    python -m model.predict --export
