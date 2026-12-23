import { useMemo, useState } from "react";
import { Bar, BarChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Scatter, ScatterChart, Tooltip, XAxis, YAxis, ZAxis } from "recharts";
import { api, EngineGame, EngineGamesResponse, EngineProp, EnginePropsResponse, PropTier, PropsEvalRow } from "../api";
import { Monogram, Seg, Spinner, TeamTag } from "../components/common";
import { fmtLine, fmtPct } from "../lib/format";
import { useSticky } from "../lib/sticky";
import { chartTheme } from "../lib/theme";
import { useQuery } from "../lib/useQuery";
import { useMeta } from "../state";

type View = "games" | "props";

export default function Predictions() {
  const { meta } = useMeta();
  const [view, setView] = useSticky<View>("predictions.view", "games");
  const [week, setWeek] = useSticky<number | null>("predictions.week2", null);
  const w = week ?? meta?.week ?? null;
  const games = useQuery<EngineGamesResponse>(meta && w ? api.engineGames.url(meta.season, w) : null);
  const weeks = games.data?.weeks ?? Array.from({ length: 18 }, (_, i) => ({ week: i + 1, played: false, lines: false }));

  return (
    <div className="pe">
      <div className="pe-hero" data-tour="predictions-games">
        <div>
          <div className="pe-eyebrow">Prediction engines · {meta?.season ?? ""}</div>
          <h1>Predictions</h1>
          <p className="muted">Two models, one page. A game engine (team ratings, adjusted for who is starting at quarterback) calls every winner, margin and score. A props engine corrects the baseline projection with the game engine's view of each matchup, then puts a probability on every line. Each week is judged from earlier weeks only.</p>
        </div>
        <div className="pe-hero-controls">
          <Seg value={view} onChange={setView} options={[{ v: "games", l: "Games" }, { v: "props", l: "Player props" }]} />
          <div className="pe-weeks" role="tablist" aria-label="Week">
            {weeks.map((x) => (
              <button key={x.week} role="tab" aria-label={`Week ${x.week}`} aria-selected={x.week === w} className={`pe-wk ${x.week === w ? "on" : ""} ${x.played ? "done" : ""}`}
                onClick={() => setWeek(x.week === meta?.week ? null : x.week)} title={x.played ? "played" : x.lines ? "lines posted" : "no lines yet"}>
                {x.week}
              </button>
            ))}
          </div>
        </div>
      </div>
      {view === "games" ? <GamesView q={games} /> : <PropsView season={meta?.season ?? null} week={w} />}
    </div>
  );
}

/* ------------------------------------------------------------------ games */

function GamesView({ q }: { q: { data: EngineGamesResponse | null; loading: boolean; error: string | null } }) {
  const d = q.data;
  if (q.error && !d) return <div className="panel empty">Could not load the game engine: {q.error}</div>;
  if (!d) return <div className="panel empty"><Spinner /> Building ratings…</div>;
  const rec = d.season_record;
  const su = rec.reduce((a, r) => a + r.su_wins, 0), n = rec.reduce((a, r) => a + r.games, 0);
  const aw = rec.reduce((a, r) => a + r.ats_wins, 0), al = rec.reduce((a, r) => a + r.ats_losses, 0), ap = rec.reduce((a, r) => a + r.ats_pushes, 0);
  const bt = d.backtest.total;
  const upcoming = d.games.filter((g) => !g.played), done = d.games.filter((g) => g.played);
  const qbAlerts = upcomingStarters(d.games);

  return (
    <>
      <div className="pe-tiles">
        <Tile k="Winners this season" v={n ? `${su}-${n - su}` : "–"} s={n ? `${fmtPct(su / n)} straight up · reconstructed` : "no games yet"} tone={n && su / n > 0.6 ? "over" : ""} />
        <Tile k="Against the spread" v={aw + al ? `${aw}-${al}${ap ? `-${ap}` : ""}` : "–"} s={aw + al ? `${fmtPct(aw / (aw + al), 1)} · break-even 52.4% · reconstructed` : ""} tone={aw + al && aw / (aw + al) > 0.524 ? "over" : "under"} />
        <Tile k={`Backtest since ${d.backtest.since}`} v={fmtPct(bt.straight_up, 1)} s={`${bt.games.toLocaleString()} games, winners called`} />
        <Tile k="Avg miss on margin" v={`${bt.mae.toFixed(1)} pts`} s={`the market misses by ${bt.market_mae.toFixed(1)}`} />
        <Tile k="QB changes this week" v={String(qbAlerts)} s="starters below the team's usual" tone={qbAlerts ? "warn" : ""} />
        <Tile k="Wind unders this week" v={String(d.games.filter((g) => g.signals.length && !g.played).length)}
          s={d.wind_record.hit != null ? `${fmtPct(d.wind_record.hit, 1)} over ${d.wind_record.n} games since ${d.wind_record.since}` : ""} tone="accent" />
      </div>

      {upcoming.length > 0 && <SectionHead title={`Week ${d.week}`} sub={`${upcoming.length} game${upcoming.length === 1 ? "" : "s"} to play · sorted by kickoff`} />}
      <div className="pe-cards">{upcoming.map((g) => <GameCard key={g.game_id} g={g} />)}</div>
      {done.length > 0 && <SectionHead title="Final" sub="How the calls held up" />}
      <div className="pe-cards">{done.map((g) => <GameCard key={g.game_id} g={g} />)}</div>

      <div className="pe-grid">
        <div className="panel">
          <div className="panel-head"><h3>Power ratings</h3><span className="hint">points better than an average team, neutral field</span></div>
          <PowerBars rows={d.power} />
        </div>
        <div className="panel">
          <div className="panel-head"><h3>Season against the spread</h3><span className="hint">wins up, losses down, by week</span></div>
          <AtsChart rows={rec} />
          <div className="panel-head" style={{ marginTop: 18 }}><h3>Is a 70% call really 70%?</h3><span className="hint">since {d.backtest.since}</span></div>
          <Calibration rows={d.backtest.calibration} />
        </div>
      </div>

      <WindPanel r={d.wind_record} />

      <div className="panel pe-honest">
        <div className="panel-head"><h3>The honest part</h3><span className="hint">{d.model_version} · σ {d.sigma}</span></div>
        <p>Since {d.backtest.since} the engine has called <b>{fmtPct(bt.straight_up, 1)}</b> of winners, but against the spread it is <b>{fmtPct(bt.ats_wins / bt.ats_n, 1)}</b> ({bt.ats_wins.toLocaleString()} of {bt.ats_n.toLocaleString()}), short of the 52.4% that beats standard pricing. The closing line misses the final margin by {bt.market_mae.toFixed(2)} points on average; the engine misses by {bt.mae.toFixed(2)}. Read an edge as "the engine disagrees here, look closer", not as a bet. Where it earns its keep: predicted scores, weeks before lines are posted, and flagging when a backup quarterback moves a game.</p>
        <p>This season's record is reconstructed: today's engine run back over the weeks already played, with the quarterbacks who actually started. It is not a log of picks made before kickoff. Each game is rated only from earlier ones, but how much a quarterback change counts and how spread out results are were fitted on many of these same seasons, so the backtest is slightly flattering.</p>
        <div className="tbl-wrap"><table className="tbl">
          <thead><tr><th className="left">Season</th><th>Games</th><th>Winners</th><th>ATS</th><th>Edge 3+ ATS</th><th>Miss</th><th>Market miss</th></tr></thead>
          <tbody>{[...d.backtest.by_season].reverse().map((s) => (
            <tr key={s.season}><td className="left">{s.season}</td><td className="num">{s.games}</td><td className="num">{fmtPct(s.straight_up, 1)}</td>
              <td className={`num ${s.ats_wins / s.ats_n > 0.524 ? "over" : ""}`}>{fmtPct(s.ats_wins / s.ats_n, 1)}</td>
              <td className={`num ${s.strong_n && s.strong_wins / s.strong_n > 0.524 ? "over" : ""}`}>{s.strong_n ? `${fmtPct(s.strong_wins / s.strong_n, 0)} (${s.strong_n})` : "–"}</td>
              <td className="num">{s.mae.toFixed(1)}</td><td className="num muted">{s.market_mae.toFixed(1)}</td></tr>
          ))}</tbody>
        </table></div>
      </div>
    </>
  );
}

/** Starters in unplayed games who project at least a point worse than their
 *  team's usual quarterback. */
function upcomingStarters(games: EngineGame[]): number {
  return games.filter((g) => !g.played).reduce((n, g) => n + ((g.home_qb_adj ?? 0) <= -1 ? 1 : 0) + ((g.away_qb_adj ?? 0) <= -1 ? 1 : 0), 0);
}

function WindPanel({ r }: { r: EngineGamesResponse["wind_record"] }) {
  return (
    <div className="panel pe-wind">
      <div className="panel-head"><h3>The signal that survives: wind</h3><span className="hint">open-air games, sustained wind {r.threshold_mph}+ mph at kickoff</span></div>
      <div className="pe-wind-body">
        <div className="pe-wind-big"><div className="v">{r.hit != null ? fmtPct(r.hit, 1) : "–"}</div><div className="muted small">of {r.n} games went under the closing total since {r.since}, landing {r.avg_points_below_total?.toFixed(1)} points below it on average</div></div>
        <div className="pe-eras">
          {r.by_era.map((e) => (
            <div key={e.era} className="pe-era">
              <div className="col"><span style={{ height: `${Math.max(4, (e.hit - 0.4) / 0.25 * 100)}%` }} className={e.hit > 0.524 ? "over" : "under"} /></div>
              <div className="mono small">{fmtPct(e.hit, 0)}</div>
              <div className="faint small">{e.era}s · {e.n}</div>
            </div>
          ))}
        </div>
        <p className="muted small">Twenty seasons of closing spreads gave the efficiency models nothing to beat: home underdogs, big road underdogs and backup-quarterback fades all land between 45% and 54% and flip from era to era. Wind is the exception: the under clears break-even in every five-year era. Upcoming games use the stadium forecast at kickoff hour, so a forecast can still change.</p>
      </div>
    </div>
  );
}

function SectionHead({ title, sub }: { title: string; sub?: string }) {
  return <div className="pe-section"><h2>{title}</h2>{sub && <span className="muted small">{sub}</span>}</div>;
}

function Tile({ k, v, s, tone = "" }: { k: string; v: string; s?: string; tone?: string }) {
  return <div className={`pe-tile ${tone}`}><div className="k">{k}</div><div className="v">{v}</div>{s && <div className="s">{s}</div>}</div>;
}

const spreadText = (team: string, margin: number) => {
  const m = Math.round(Math.abs(margin) * 2) / 2;
  return m === 0 ? "Pick'em" : `${team} −${fmtLine(m)}`;
};
const kickoffText = (iso: string | null) => iso ? new Date(iso).toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" }) : "TBD";

function GameCard({ g }: { g: EngineGame }) {
  const { teamByAbbr } = useMeta();
  const hc = teamByAbbr.get(g.home)?.team_color ?? "var(--cat-1)";
  const ac = teamByAbbr.get(g.away)?.team_color ?? "var(--cat-2)";
  const homeP = g.win_prob;
  const marketFav = g.spread_line === null ? null : g.spread_line >= 0 ? g.home : g.away;
  const bigEdge = g.edge !== null && Math.abs(g.edge) >= 3;
  const row = (team: string, qb: string | null, adj: number | null, pts: number, score: number | null, color: string, isPick: boolean) => (
    <div className={`pe-team ${isPick ? "pick" : ""}`}>
      <span className="pe-bar" style={{ background: `linear-gradient(180deg, ${color}, color-mix(in srgb, ${color} 60%, white))` }} />
      <div className="pe-team-main">
        <div className="pe-team-name"><TeamTag abbr={team} name /></div>
        <div className="pe-qb">{qb ?? "QB unknown"}{adj !== null && adj <= -1 && <span className="pe-flag" title="This starter projects worse than the team's usual quarterback">backup QB {adj.toFixed(1)}</span>}</div>
      </div>
      <div className="pe-score">
        {g.played ? <><span className="final">{score}</span><span className="proj">{pts.toFixed(0)}</span></> : <span className="final">{pts.toFixed(0)}</span>}
      </div>
    </div>
  );
  return (
    <div className={`pe-card ${bigEdge && !g.played ? "hot" : ""}`}>
      <div className="pe-card-head">
        <span>{kickoffText(g.kickoff)}{g.neutral ? " · neutral" : ""}</span>
        {g.played ? <Verdict g={g} /> : bigEdge ? <span className="pe-chip accent">edge {Math.abs(g.edge!).toFixed(1)}</span> : null}
      </div>
      {row(g.away, g.away_qb, g.away_qb_adj, g.pred_away_pts, g.away_score, ac, g.pick === g.away)}
      {row(g.home, g.home_qb, g.home_qb_adj, g.pred_home_pts, g.home_score, hc, g.pick === g.home)}
      <div className="pe-prob" aria-label={`${g.home} win probability ${fmtPct(homeP)}`}>
        <div style={{ width: `${(1 - homeP) * 100}%`, background: ac }} />
        <div style={{ width: `${homeP * 100}%`, background: hc }} />
      </div>
      <div className="pe-prob-labels"><span>{fmtPct(1 - homeP)}</span><span className="muted small">win probability</span><span>{fmtPct(homeP)}</span></div>
      <div className="pe-lines">
        <div><span className="k">Engine</span><span className="v">{spreadText(g.pick, Math.abs(g.pred_margin))}</span></div>
        <div><span className="k">Market</span><span className="v">{marketFav === null ? "no line yet" : spreadText(marketFav, Math.abs(g.spread_line!))}</span></div>
        <div><span className="k">Total</span><span className="v">{g.pred_total.toFixed(1)}{g.total_line !== null && <span className="muted"> / {fmtLine(g.total_line)}</span>}</span></div>
      </div>
      <WeatherLine w={g.weather} />
      {g.signals.map((sg) => (
        <div key={sg.kind} className={`pe-signal ${sg.result ?? ""}`}>
          <span className="pe-signal-k">Signal</span>{sg.text}
          {sg.result && <span className={`pe-chip ${sg.result === "win" ? "over" : sg.result === "loss" ? "under" : "push"}`}>{sg.result === "win" ? "✓ hit" : sg.result === "loss" ? "✗ miss" : "push"}</span>}
        </div>
      ))}
      {g.ats_pick && !g.played && Math.abs(g.edge ?? 0) >= 1 && <div className="pe-lean">Leans <b>{g.ats_pick}</b> against the spread by {Math.abs(g.edge!).toFixed(1)} pts</div>}
    </div>
  );
}

function WeatherLine({ w }: { w: EngineGame["weather"] }) {
  if (!w) return null;
  if (w.indoor) return <div className="pe-wx muted small">Indoors</div>;
  const parts = [
    w.temp != null ? `${Math.round(w.temp)}°F` : null,
    w.wind != null ? `wind ${Math.round(w.wind)} mph${w.gust != null && w.gust > (w.wind ?? 0) + 5 ? ` (gusts ${Math.round(w.gust)})` : ""}` : null,
    w.precip != null && w.precip >= 30 ? `${w.precip}% chance of rain or snow` : null,
  ].filter(Boolean);
  if (!parts.length) return null;
  return <div className={`pe-wx small ${(w.wind ?? 0) >= 15 ? "windy" : "muted"}`}>{w.source === "forecast" ? "Forecast" : "Kickoff"}: {parts.join(" · ")}</div>;
}

function Verdict({ g }: { g: EngineGame }) {
  return (
    <span className="pe-verdict">
      <span className={`pe-chip ${g.won ? "over" : "under"}`}>{g.won ? "✓ winner" : "✗ winner"}</span>
      {g.ats_result && <span className={`pe-chip ${g.ats_result === "win" ? "over" : g.ats_result === "loss" ? "under" : "push"}`}>{g.ats_result === "win" ? "✓" : g.ats_result === "loss" ? "✗" : "–"} ATS</span>}
    </span>
  );
}

function PowerBars({ rows }: { rows: { team: string; rating: number; change: number }[] }) {
  const { teamByAbbr } = useMeta();
  const max = Math.max(1, ...rows.map((r) => Math.abs(r.rating)));
  return (
    <div className="pe-power">
      {rows.map((r, i) => {
        const c = teamByAbbr.get(r.team)?.team_color ?? "var(--accent)";
        const pct = (Math.abs(r.rating) / max) * 50;
        return (
          <div key={r.team} className="pe-pow-row">
            <span className="rank">{i + 1}</span>
            <span className="team"><TeamTag abbr={r.team} /></span>
            <span className="track">
              <span className="mid" />
              <span className="fill" style={{ background: `linear-gradient(90deg, ${c}, color-mix(in srgb, ${c} 55%, white))`, boxShadow: `inset 0 0 0 1px color-mix(in srgb, ${c} 50%, white)`, left: r.rating >= 0 ? "50%" : `${50 - pct}%`, width: `${pct}%` }} />
            </span>
            <span className={`val ${r.rating >= 0 ? "" : "muted"}`}>{r.rating > 0 ? "+" : ""}{r.rating.toFixed(1)}</span>
            <span className={`chg ${r.change > 0.5 ? "over" : r.change < -0.5 ? "under" : "faint"}`} title="change since week 1">{r.change > 0 ? "▲" : r.change < 0 ? "▼" : "·"}{Math.abs(r.change).toFixed(1)}</span>
          </div>
        );
      })}
    </div>
  );
}

function AtsChart({ rows }: { rows: { week: number; ats_wins: number; ats_losses: number }[] }) {
  const t = chartTheme();
  const data = rows.map((r) => ({ week: r.week, wins: r.ats_wins, losses: -r.ats_losses }));
  if (!data.length) return <div className="empty">No games graded yet this season.</div>;
  return (
    <ResponsiveContainer width="100%" height={180}>
      <BarChart data={data} stackOffset="sign" margin={{ top: 6, right: 6, left: -24, bottom: 0 }}>
        <CartesianGrid stroke={t.grid} vertical={false} />
        <XAxis dataKey="week" tick={{ fill: t.tick, fontSize: 11 }} stroke={t.axis} />
        <YAxis tick={{ fill: t.tick, fontSize: 11 }} stroke={t.axis} tickFormatter={(v) => String(Math.abs(v))} />
        <ReferenceLine y={0} stroke={t.axis} />
        <Tooltip contentStyle={t.tooltip} formatter={(v: number, k: string) => [Math.abs(v), k]} labelFormatter={(l) => `Week ${l}`} />
        <Bar dataKey="wins" stackId="a" fill={t.over} radius={[3, 3, 0, 0]} />
        <Bar dataKey="losses" stackId="a" fill={t.under} radius={[3, 3, 0, 0]} />
      </BarChart>
    </ResponsiveContainer>
  );
}

function Calibration({ rows }: { rows: { pred: number; actual: number; n: number }[] }) {
  const t = chartTheme();
  const data = rows.map((r) => ({ x: Math.round(r.pred * 1000) / 10, y: Math.round(r.actual * 1000) / 10, n: r.n }));
  return (
    <ResponsiveContainer width="100%" height={200}>
      <ScatterChart margin={{ top: 6, right: 10, left: -18, bottom: 0 }}>
        <CartesianGrid stroke={t.grid} />
        <XAxis type="number" dataKey="x" domain={[0, 100]} tick={{ fill: t.tick, fontSize: 11 }} stroke={t.axis} tickFormatter={(v) => `${v}%`} name="predicted" />
        <YAxis type="number" dataKey="y" domain={[0, 100]} tick={{ fill: t.tick, fontSize: 11 }} stroke={t.axis} tickFormatter={(v) => `${v}%`} name="home won" />
        <ZAxis type="number" dataKey="n" range={[30, 220]} name="games" />
        <ReferenceLine segment={[{ x: 0, y: 0 }, { x: 100, y: 100 }]} stroke={t.muted} strokeDasharray="4 4" />
        <Tooltip contentStyle={t.tooltip} formatter={(v: number, k: string) => [k === "games" ? v : `${v}%`, k]} />
        <Scatter data={data} fill={t.accent} />
      </ScatterChart>
    </ResponsiveContainer>
  );
}

/* ------------------------------------------------------------------ props */

const GROUPS = ["All", "Passing", "Rushing", "Receiving", "Combined", "Defense", "Kicking"] as const;
type SortKey = "confidence" | "edge" | "player";

function PropsView({ season, week }: { season: number | null; week: number | null }) {
  const q = useQuery<EnginePropsResponse>(season && week ? api.engineProps.url(season, week) : null);
  const [group, setGroup] = useSticky<(typeof GROUPS)[number]>("predictions.propGroup", "All");
  const [minTier, setMinTier] = useSticky<TierFilter>("predictions.minTier", "lean");
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState<SortKey>("confidence");
  const d = q.data;

  const rows = useMemo(() => {
    if (!d) return [];
    const s = search.trim().toLowerCase();
    return d.rows
      .filter((r) => group === "All" || r.group === group)
      .filter((r) => minTier === "all" || (r.tier !== null && TIER_RANK[r.tier] >= TIER_RANK[minTier]))
      .filter((r) => !s || r.player_name.toLowerCase().includes(s) || (r.team ?? "").toLowerCase() === s)
      .sort((a, b) => Number(!!a.played) - Number(!!b.played) || (sort === "player" ? a.player_name.localeCompare(b.player_name)
        : sort === "edge" ? Math.abs(b.edge ?? 0) / Math.max(1, b.line) - Math.abs(a.edge ?? 0) / Math.max(1, a.line)
        : (b.confidence ?? 0) - (a.confidence ?? 0)));
  }, [d, group, minTier, search, sort]);

  if (q.error && !d) return <div className="panel empty">Could not load the props engine: {q.error}</div>;
  if (!d) return <div className="panel empty"><Spinner /> Projecting props…</div>;
  const ev = d.evaluation.total;
  const lastWeek = d.evaluation.weeks.at(-1)?.week;
  const live = d.rows.filter((r) => !r.played && r.tier !== null);
  const top = [...live].sort((a, b) => (b.confidence ?? 0) - (a.confidence ?? 0)).slice(0, 8);
  const tierHit = Object.fromEntries(d.evaluation.tiers.map((t) => [t.tier, t]));

  return (
    <>
      <div className="pe-ladder">
        <div className="pe-ladder-head">
          <div className="k">Track record by confidence</div>
          <div className="muted small">{lastWeek ? `Weeks 4 to ${lastWeek}, each` : "Each week"} predicted only from earlier weeks, graded against the closing line. The mark is a coin flip (50%). The feed has no prices, so this is how often calls were right, not whether they would have made money.</div>
        </div>
        {(["elite", "strong", "lean"] as PropTier[]).map((t) => {
          const x = tierHit[t];
          const n = live.filter((r) => r.tier && TIER_RANK[r.tier] >= TIER_RANK[t]).length;
          const pct = x?.hit ?? 0;
          return (
            <div key={t} className={`pe-rung tier-${t}`}>
              <TierBadge tier={t} />
              <div className="bar"><span style={{ width: `${Math.max(0, (pct - 0.45) / 0.2) * 100}%` }} /><i style={{ left: `${((COIN_FLIP - 0.45) / 0.2) * 100}%` }} /></div>
              <div className="hit">{x?.hit != null ? fmtPct(x.hit, 1) : "–"}</div>
              <div className="muted small">{x?.n.toLocaleString() ?? 0} graded · <b>{n}</b> this week</div>
            </div>
          );
        })}
        <div className="pe-ladder-foot muted small">{ev
          ? <>Every call: {fmtPct(ev.engine_hit, 1)} (baseline {fmtPct(ev.baseline_hit, 1)}) · avg miss {ev.engine_mae.toFixed(2)} vs the line's {ev.line_mae.toFixed(2)}</>
          : "No track record yet: this server has no graded predictions from enough weeks to score the engine."}</div>
      </div>

      {top.length > 0 && <SectionHead title="Top plays" sub="Highest confidence, games not yet played. Check the price before reading one as value." />}
      <div className="pe-plays">{top.map((r) => <PlayCard key={r.player_id + r.market} r={r} />)}</div>

      <div className="panel">
        <div className="pe-filters">
          <Seg value={group} onChange={setGroup} options={GROUPS.map((g) => ({ v: g, l: g }))} />
          <Seg value={minTier} onChange={setMinTier} options={[{ v: "elite", l: "Elite" }, { v: "strong", l: "Strong+" }, { v: "lean", l: "Lean+" }, { v: "all", l: "All" }]} />
          <input className="input" placeholder="Player or team" value={search} onChange={(e) => setSearch(e.target.value)} style={{ maxWidth: 180 }} />
          <span className="muted small" style={{ marginLeft: "auto" }}>{rows.length} props</span>
        </div>
        <div className="tbl-wrap"><table className="tbl pe-props">
          <thead><tr>
            <th className="left sortable" onClick={() => setSort("player")}>Player</th><th className="left">Market</th><th>Line</th>
            <th>Projection</th><th>Baseline</th><th className="sortable" onClick={() => setSort("confidence")}>Over probability</th>
            <th className="sortable" onClick={() => setSort("edge")}>Call</th><th className="left">Why</th>
          </tr></thead>
          <tbody>{rows.slice(0, 300).map((r) => (
            <tr key={r.player_id + r.market} className={r.played ? "faint" : ""}>
              <td className="left"><span className="pe-player"><Monogram name={r.player_name} team={r.team} size={26} /><span><b>{r.player_name}</b><span className="muted small"> {r.team}{r.opponent ? ` vs ${r.opponent}` : ""}</span></span></span></td>
              <td className="left">{r.market_label}</td>
              <td className="num">{fmtLine(r.line)}</td>
              <td className={`num ${r.edge === null ? "" : r.edge > 0 ? "over" : "under"}`}>{r.projection?.toFixed(1) ?? "–"}</td>
              <td className="num muted">{r.baseline?.toFixed(1) ?? "–"}</td>
              <td className="num"><ProbBar p={r.p_over} /></td>
              <td className="num">{r.side ? <span className="pe-call">{r.tier && <TierBadge tier={r.tier} small />}<span className={`pe-chip ${r.side === "over" ? "over" : "under"}`}>{r.side.toUpperCase()}</span></span> : "–"}</td>
              <td className="left pe-why" title={r.reasons.join("; ")}>{r.reasons[0] ?? ""}</td>
            </tr>
          ))}</tbody>
        </table></div>
        {rows.length > 300 && <div className="hint" style={{ marginTop: 8 }}>Showing the first 300. Narrow by market or search to see the rest.</div>}
        {rows.length === 0 && <div className="empty">{d.rows.length === 0
          ? `No prop predictions have been logged on this server for week ${d.week}.`
          : <>No props match. {minTier !== "all" && "Try a lower confidence tier."}</>}</div>}
      </div>

      <div className="pe-grid">
        <div className="panel">
          <div className="panel-head"><h3>Lean+ calls by week</h3><span className="hint">each week predicted from earlier weeks only</span></div>
          <WeekHits rows={d.evaluation.weeks} />
        </div>
        <div className="panel">
          <div className="panel-head"><h3>By market</h3><span className="hint">confident calls · all calls</span></div>
          <MarketTable rows={d.evaluation.markets} labels={Object.fromEntries(d.rows.map((r) => [r.market, r.market_label]))} />
        </div>
      </div>
      <div className="panel pe-honest">
        <div className="panel-head"><h3>How it works</h3><span className="hint">{d.model_version} on top of {d.baseline_version}</span></div>
        <p>For each market the engine learns, from every earlier week this season, how far to move off the line toward the baseline projection (recent form times opponent), and how much to adjust for game context from the game engine: a team expected to score more than usual gets more volume, and a team expected to trail throws more and runs less. A second fit turns the projection into an over probability, which is what corrects lopsided stats like sacks and longest rush, where a projected average above the line still lands under more often than not.</p>
        <p>v2 adds what the player's role says: the expected value of the targets and carries he has been getting (less noisy than what he did with them), whether that share is growing or shrinking, and the opportunity left behind when a teammate is ruled out. Line movement was tested and dropped: against the closing line it predicts nothing.</p>
        <p className="muted small">ESPN's prop feed carries lines but not prices, so a hit rate here says how often a call was right and nothing about profit. That matters most in the top tier, which leans on sack unders: books often price those worse than -110, where even a 60% hit rate can lose money.</p>
      </div>
    </>
  );
}

// What a hit rate is drawn against. Not a break-even: that needs the price of
// each prop, and the feed these are graded on carries lines without prices.
const COIN_FLIP = 0.5;

type TierFilter = PropTier | "all";
const TIER_RANK: Record<PropTier, number> = { lean: 1, strong: 2, elite: 3 };
const TIER_LABEL: Record<PropTier, string> = { elite: "Elite", strong: "Strong", lean: "Lean" };

function TierBadge({ tier, small = false }: { tier: PropTier; small?: boolean }) {
  return <span className={`pe-tier tier-${tier} ${small ? "sm" : ""}`}>{"★".repeat(TIER_RANK[tier])}{!small && <> {TIER_LABEL[tier]}</>}</span>;
}

function Ring({ p, side }: { p: number; side: "over" | "under" }) {
  const shown = side === "over" ? p : 1 - p;
  const r = 26, c = 2 * Math.PI * r;
  return (
    <svg width="64" height="64" viewBox="0 0 64 64" className={`pe-ring side-${side}`} aria-label={`${fmtPct(shown)} ${side}`}>
      <circle cx="32" cy="32" r={r} className="bg" />
      <circle cx="32" cy="32" r={r} className="fg" strokeDasharray={`${shown * c} ${c}`} transform="rotate(-90 32 32)" />
      <text x="32" y="36" textAnchor="middle">{Math.round(shown * 100)}%</text>
    </svg>
  );
}

function PlayCard({ r }: { r: EngineProp }) {
  return (
    <div className={`pe-play side-${r.side}`}>
      <div className="pe-play-top">
        <Monogram name={r.player_name} team={r.team} size={34} />
        <div className="who"><b>{r.player_name}</b><span className="muted small">{r.team}{r.opponent ? ` vs ${r.opponent}` : ""} · {kickoffText(r.kickoff)}</span></div>
      </div>
      <div className="pe-play-mid">
        <div>
          <div className="mkt">{r.market_label}{r.tier && <TierBadge tier={r.tier} small />}</div>
          <div className="call">{r.side?.toUpperCase()} {fmtLine(r.line)}</div>
          <div className="muted small">projects {r.projection?.toFixed(1)} · baseline {r.baseline?.toFixed(1)}</div>
        </div>
        {r.p_over !== null && r.side && <Ring p={r.p_over} side={r.side} />}
      </div>
      {r.reasons.length > 0 && <ul className="pe-why-list">{r.reasons.map((t) => <li key={t}>{t}</li>)}</ul>}
    </div>
  );
}

function ProbBar({ p }: { p: number | null }) {
  if (p === null) return <span className="muted">–</span>;
  return (
    <span className="pe-pbar" title={`${fmtPct(p, 1)} over`}>
      <span className="mono">{fmtPct(p)}</span>
      <span className="trk"><span className="mid" /><span className={p >= 0.5 ? "over" : "under"} style={{ left: p >= 0.5 ? "50%" : `${p * 100}%`, width: `${Math.abs(p - 0.5) * 100}%` }} /></span>
    </span>
  );
}

function WeekHits({ rows }: { rows: (PropsEvalRow & { week: number })[] }) {
  const t = chartTheme();
  if (!rows.length) return <div className="empty">No graded weeks yet.</div>;
  const data = rows.map((r) => ({ week: r.week, hit: r.strong_hit === null ? null : Math.round(r.strong_hit * 1000) / 10, all: Math.round(r.engine_hit * 1000) / 10, n: r.strong_n }));
  return (
    <ResponsiveContainer width="100%" height={220}>
      <BarChart data={data} margin={{ top: 6, right: 6, left: -18, bottom: 0 }}>
        <CartesianGrid stroke={t.grid} vertical={false} />
        <XAxis dataKey="week" tick={{ fill: t.tick, fontSize: 11 }} stroke={t.axis} />
        <YAxis domain={[40, 70]} ticks={[40, 45, 50, 55, 60, 65, 70]} tick={{ fill: t.tick, fontSize: 11 }} stroke={t.axis} tickFormatter={(v) => `${v}%`} />
        <ReferenceLine y={COIN_FLIP * 100} stroke={t.push} strokeDasharray="4 4" label={{ value: "coin flip", fill: t.push, fontSize: 10, position: "insideBottomRight" }} />
        <Tooltip contentStyle={t.tooltip} labelFormatter={(l) => `Week ${l}`} formatter={(v: number, k: string) => [k === "n" ? v : `${v}%`, k === "hit" ? "confident calls" : k]} />
        <Bar dataKey="hit" radius={[3, 3, 0, 0]} fill={t.accent} />
      </BarChart>
    </ResponsiveContainer>
  );
}

function MarketTable({ rows, labels }: { rows: (PropsEvalRow & { market: string })[]; labels: Record<string, string> }) {
  if (!rows.length) return <div className="empty">No graded calls yet.</div>;
  const pretty = (m: string) => labels[m] ?? m.replace(/^player_/, "").replace(/_/g, " ");
  return (
    <div className="tbl-wrap"><table className="tbl">
      <thead><tr><th className="left">Market</th><th>Confident</th><th>All</th><th>Baseline</th></tr></thead>
      <tbody>{rows.map((r) => (
        <tr key={r.market}>
          <td className="left">{pretty(r.market)}</td>
          <td className={`num ${r.strong_n >= 30 && r.strong_hit !== null ? "" : "muted"}`}>{r.strong_hit === null ? "–" : `${fmtPct(r.strong_hit, 0)}`}<span className="faint small"> {r.strong_n}</span></td>
          <td className="num">{fmtPct(r.engine_hit, 0)}</td>
          <td className="num muted">{fmtPct(r.baseline_hit, 0)}</td>
        </tr>
      ))}</tbody>
    </table></div>
  );
}
