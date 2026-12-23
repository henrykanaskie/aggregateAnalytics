"""Dataset access: dtype drift and schema breaks.

Both failures these cover are silent-by-default. `season` shipped as Float64
makes `pl.col("season") == 2009` match nothing; a schema break unioned with
`missing_columns="insert"` returns half a table full of nulls.
"""

import polars as pl
import pytest

from nfl.data import KEY_DTYPES, SchemaBreak, UNSAFE_UNION, normalize_keys, scan


@pytest.mark.parametrize(
    "values, dtype",
    [
        ([2009.0, 2010.0], pl.Float64),   # injuries, 2009-2020
        (["2006", "2007"], pl.String),    # ff_opportunity
    ],
)
def test_key_columns_are_cast_back_to_integers(values, dtype):
    lf = pl.LazyFrame({"season": pl.Series(values, dtype=dtype), "week": [1, 2]})
    out = normalize_keys(lf).collect()
    assert out["season"].dtype == KEY_DTYPES["season"]
    # The point of the cast: an ordinary integer comparison has to work.
    assert out.filter(pl.col("season") == int(float(values[0]))).height == 1


def test_normalize_keys_leaves_correct_dtypes_alone():
    lf = pl.LazyFrame({"season": pl.Series([2020], dtype=pl.Int32), "other": ["x"]})
    assert normalize_keys(lf).collect()["season"].dtype == pl.Int32


def test_unparseable_key_becomes_null_rather_than_raising():
    lf = pl.LazyFrame({"season": ["not a season"]})
    assert normalize_keys(lf).collect()["season"][0] is None


def test_unsafe_union_datasets_refuse_to_scan():
    for name, replacement in UNSAFE_UNION.items():
        with pytest.raises(SchemaBreak, match=replacement.split(".")[-1]):
            scan(name)


@pytest.mark.needs_data
def test_unsafe_union_can_be_opted_out_of():
    """The profiler reports *on* the mess, so it has to be able to read it."""
    for name in UNSAFE_UNION:
        assert isinstance(scan(name, strict=False), pl.LazyFrame)


# --- one season, written once -------------------------------------------------------

def test_the_host_and_the_code_agree_on_the_season(monkeypatch):
    import re
    from nfl.data import DEFAULT_SEASON, REPO_ROOT, current_season
    hosted = re.search(r'key: NFL_SEASON\s+value: "(\d+)"', (REPO_ROOT / "render.yaml").read_text())
    assert int(hosted.group(1)) == DEFAULT_SEASON
    monkeypatch.delenv("NFL_SEASON", raising=False)
    assert current_season() == DEFAULT_SEASON
    monkeypatch.setenv("NFL_SEASON", "2031")
    assert current_season() == 2031


# --- writing the cache -------------------------------------------------------------

def test_a_write_that_dies_leaves_the_old_file(tmp_path):
    from nfl.data import write_parquet
    path = tmp_path / "t.parquet"
    write_parquet(pl.DataFrame({"a": [1]}), path)

    class Dies:
        def write_parquet(self, out, **kw):
            out.write_bytes(b"half")
            raise OSError("disk full")

    with pytest.raises(OSError):
        write_parquet(Dies(), path)
    assert pl.read_parquet(path)["a"].to_list() == [1]
    assert [p.name for p in tmp_path.iterdir()] == ["t.parquet"]


# --- a refresh that did not refresh --------------------------------------------------

@pytest.fixture
def ingest(monkeypatch, tmp_path):
    from data_handling import ingest as m
    monkeypatch.setattr(m, "DATA_DIR", tmp_path / "raw")
    monkeypatch.setattr(m, "MANIFEST", tmp_path / "manifest.json")
    monkeypatch.setattr(m, "PRED_PATH", tmp_path / "predictions.parquet")
    monkeypatch.setattr(m.nfl, "clear_cache", lambda: None)

    def run(started: bool, **broken) -> int:
        def loader(name):
            def load(seasons, **kw):
                if name in broken:
                    raise broken[name]
                return pl.DataFrame({"season": seasons, "x": [1]})
            return load
        for name in (*m.CORE, "snap_counts"):
            monkeypatch.setattr(m.REGISTRY[name], "loader", loader(name))
        monkeypatch.setattr(m, "_season_started", lambda season: started)
        monkeypatch.setattr("sys.argv", ["ingest", "--only", *m.CORE, "snap_counts", "--start", "2026", "--end", "2026", "--refresh"])
        return m.main()
    return run


def test_a_failed_core_table_fails_the_run(ingest, capsys):
    assert ingest(started=True) == 0
    assert ingest(started=True, pbp=ConnectionError("down")) == 1
    assert "pbp 2026" in capsys.readouterr().err
    assert ingest(started=False, schedules=ConnectionError("down")) == 1


def test_a_missing_side_table_or_an_unplayed_season_does_not(ingest):
    assert ingest(started=True, snap_counts=ConnectionError("down")) == 0
    assert ingest(started=False, pbp=ValueError("no such season yet"), player_stats_week=ValueError("no")) == 0
