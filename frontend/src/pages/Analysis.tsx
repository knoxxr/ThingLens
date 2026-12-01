import { useMutation, useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import {
  api, getToken, ApiError, type CatalogMeta, type CorrEvent, type CorrResp, type Entity, type GapRow, type PairResp,
  type RedundantPair, type SeriesInfo, type TopPair,
} from "../api";
import { CorrLegend, Heatmap, LagCurve, ZOverlay, corrColor } from "../components/CorrCharts";
import { ErrorBox, Loading, Status } from "../components/bits";
import { fmtAgo, fmtLag, fmtTime } from "../format";

const TABS = [
  ["analyze", "상관 분석"],
  ["events", "상관 변화"],
  ["redundancy", "중복·공백"],
  ["export", "데이터 내보내기"],
] as const;
type Tab = (typeof TABS)[number][0];

const PERIODS: [number, string][] = [[1, "1시간"], [6, "6시간"], [24, "24시간"], [72, "3일"], [168, "7일"], [720, "30일"]];
const RES: [string, string, number][] = [["1s", "1초", 1], ["10s", "10초", 10], ["1m", "1분", 60], ["10m", "10분", 600], ["1h", "1시간", 3600]];

interface Preset { asset_id?: string; semantics?: string[]; series?: string[]; hours?: number }

export default function Analysis() {
  const [sp, setSp] = useSearchParams();
  const tab = (sp.get("tab") as Tab) || "analyze";
  const [preset, setPreset] = useState<Preset | null>(null);
  const setTab = (t: Tab) => setSp(t === "analyze" ? {} : { tab: t }, { replace: true });
  const open = (p: Preset) => { setPreset(p); setTab("analyze"); };

  return (
    <>
      <div className="page-head">
        <div>
          <h1>상관 분석</h1>
          <div className="sub">ThingLens가 천천히 모아 둔 시계열 캐시로 계산합니다 — 분석할 때 ThingsBoard에 요청하지 않습니다.</div>
        </div>
      </div>
      <div className="tabs" role="tablist">
        {TABS.map(([k, label]) => (
          <button key={k} role="tab" aria-selected={tab === k} className={tab === k ? "on" : ""} onClick={() => setTab(k)}>{label}</button>
        ))}
      </div>
      {tab === "analyze" && <AnalyzeTab key={JSON.stringify(preset)} preset={preset} />}
      {tab === "events" && <EventsTab onOpen={open} />}
      {tab === "redundancy" && <RedundancyTab onOpen={open} />}
      {tab === "export" && <ExportTab />}
    </>
  );
}

function useSeries() {
  return useQuery({ queryKey: ["ts-series"], queryFn: () => api<SeriesInfo[]>("/api/timeseries/series") });
}
function useMeta() {
  return useQuery({ queryKey: ["catalog-meta"], queryFn: () => api<CatalogMeta>("/api/catalog/meta"), staleTime: Infinity });
}

function RCell({ r }: { r: number | null }) {
  const dark = typeof window !== "undefined" && window.matchMedia?.("(prefers-color-scheme: dark)").matches && document.documentElement.dataset.theme !== "light";
  if (r == null) return <span className="sub">-</span>;
  return <span className="r-cell"><span className="chip" style={{ background: corrColor(r, !!dark) }} />{r.toFixed(3)}</span>;
}

// -------------------------------------------------------------------------- 분석
function AnalyzeTab({ preset }: { preset: Preset | null }) {
  const series = useSeries();
  const meta = useMeta();
  const assets = useQuery({
    queryKey: ["assets-all"],
    queryFn: () => api<{ total: number; items: Entity[] }>("/api/entities?entity_type=ASSET&limit=1000"),
  });
  const [mode, setMode] = useState<"asset" | "series">(preset?.series ? "series" : "asset");
  const [assetId, setAssetId] = useState(preset?.asset_id ?? "");
  const [sems, setSems] = useState<string[]>(preset?.semantics ?? []);
  const [picked, setPicked] = useState<string[]>(preset?.series ?? []);
  const [filter, setFilter] = useState("");
  const [hours, setHours] = useState(preset?.hours ?? 168);
  const [res, setRes] = useState("10m");
  const [method, setMethod] = useState("pearson");
  const [diff, setDiff] = useState(false);
  const [daily, setDaily] = useState(true);
  const [sel, setSel] = useState<[number, number] | null>(null);

  const semKo = (s: string) => (s === "unknown" ? "의미 모름" : meta.data?.semantics[s]?.ko ?? s);
  const semOptions = useMemo(() => [...new Set((series.data ?? []).map((s) => s.semantic))].sort(), [series.data]);

  const run = useMutation({
    mutationFn: () => api<CorrResp>("/api/analysis/correlation", {
      method: "POST",
      body: JSON.stringify({
        ...(mode === "asset" ? { asset_id: assetId, semantics: sems.length ? sems : null } : { series: picked }),
        hours, resolution: res, method, difference: diff, remove_daily: daily,
      }),
    }),
    onSuccess: () => setSel(null),
  });
  // 다른 탭에서 조건을 채워 들어오면 바로 실행 (preset 이 바뀌면 key 로 새로 그려짐)
  useEffect(() => {
    if (preset?.asset_id || preset?.series) run.mutate();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const canRun = mode === "asset" ? !!assetId : picked.length >= 2;
  const shown = (series.data ?? []).filter((s) => !filter || s.label.toLowerCase().includes(filter.toLowerCase()) || (s.parent ?? "").toLowerCase().includes(filter.toLowerCase()));
  const d = run.data;
  const pair = sel && d ? [d.series[sel[0]].id, d.series[sel[1]].id] as const : null;

  return (
    <>
      <div className="card" style={{ marginBottom: 14 }}>
        <form className="form-grid" onSubmit={(e) => { e.preventDefault(); if (canRun) run.mutate(); }}>
          <label>대상
            <select value={mode} onChange={(e) => setMode(e.target.value as "asset" | "series")}>
              <option value="asset">에셋 하위 전체</option>
              <option value="series">시리즈 직접 선택</option>
            </select>
          </label>
          {mode === "asset" && (
            <>
              <label>에셋
                <select value={assetId} onChange={(e) => setAssetId(e.target.value)}>
                  <option value="">선택…</option>
                  {(assets.data?.items ?? []).map((a) => <option key={a.id} value={a.id}>{a.name}{a.profile ? ` (${a.profile})` : ""}</option>)}
                </select>
              </label>
              <label>측정 의미 (비우면 장치 상태 값 외 전체)
                <select multiple size={Math.min(4, Math.max(2, semOptions.length))} value={sems}
                        onChange={(e) => setSems([...e.target.selectedOptions].map((o) => o.value))}>
                  {semOptions.map((s) => <option key={s} value={s}>{semKo(s)}</option>)}
                </select>
              </label>
            </>
          )}
          <label>기간
            <select value={hours} onChange={(e) => { const h = Number(e.target.value); setHours(h); if (h > 6 && (res === "1s" || res === "10s")) setRes("1m"); }}>
              {PERIODS.map(([h, l]) => <option key={h} value={h}>최근 {l}</option>)}
            </select>
          </label>
          <label>해상도
            <select value={res} onChange={(e) => setRes(e.target.value)}>
              {RES.map(([k, l]) => <option key={k} value={k} disabled={(k === "1s" || k === "10s") && hours > 6}>{l}{k === "1s" || k === "10s" ? " (고해상도, 6시간 이내)" : ""}</option>)}
            </select>
          </label>
          <label>방법
            <select value={method} onChange={(e) => setMethod(e.target.value)}>
              <option value="pearson">피어슨 (선형)</option>
              <option value="spearman">스피어먼 (순위)</option>
            </select>
          </label>
          <label className="check"><input type="checkbox" checked={daily} onChange={(e) => setDaily(e.target.checked)} /> 하루 주기 제거</label>
          <label className="check"><input type="checkbox" checked={diff} onChange={(e) => setDiff(e.target.checked)} /> 변화량(차분)으로 비교</label>
          <div><button className="primary" disabled={!canRun || run.isPending}>{run.isPending ? "계산 중…" : "분석"}</button></div>
        </form>
        {mode === "series" && (
          <div style={{ marginTop: 10 }}>
            <div className="filters" style={{ marginBottom: 6 }}>
              <input placeholder="이름·키·상위 에셋으로 찾기" value={filter} onChange={(e) => setFilter(e.target.value)} />
              <span className="sub">{picked.length}개 선택 (2개 이상)</span>
              {picked.length > 0 && <button type="button" onClick={() => setPicked([])}>선택 해제</button>}
            </div>
            <div className="pick">
              {series.isLoading && <Loading />}
              {shown.map((s) => (
                <label key={s.id}>
                  <input type="checkbox" checked={picked.includes(s.id)}
                         onChange={(e) => setPicked(e.target.checked ? [...picked, s.id] : picked.filter((x) => x !== s.id))} />
                  {s.label} <span className="sub">{semKo(s.semantic)}{s.parent ? ` · ${s.parent}` : ""}</span>
                </label>
              ))}
              {series.data && !series.data.length && <div className="sub">아직 수집된 시계열이 없습니다. 수집 상태 화면에서 진행 상황을 확인하세요.</div>}
            </div>
          </div>
        )}
        <p className="help" style={{ marginTop: 10, marginBottom: 0 }}>
          <b>하루 주기 제거</b>: 낮에 오르고 밤에 내리는 공통 패턴 때문에 생기는 '가짜 상관'을 뺍니다.
          {" "}<b>차분</b>: 수준 대신 변화량끼리 비교해 느린 추세의 영향을 줄입니다. 유의성은 자기상관을 고려해 계산합니다.
        </p>
      </div>

      {run.error && <ErrorBox error={run.error} />}
      {d && (
        <>
          <div className="sub" style={{ marginBottom: 8 }}>
            {fmtTime(d.window.start)} ~ {fmtTime(d.window.end)} · 시점 {d.window.points.toLocaleString()}개 · 시리즈 {d.series.length}개 ·
            유의한 쌍 {d.significant_pairs} / {d.total_pairs} (거짓 발견률 5% 보정)
          </div>
          {d.sibling_deviation.length > 0 && (
            <div className="banner warning">
              {d.sibling_deviation.map((x) => <div key={x.id}>⚠ {x.message}</div>)}
            </div>
          )}
          <div className="grid two" style={{ alignItems: "start", marginBottom: 14 }}>
            <div className="card">
              <h2>상관 행렬 <span className="sub">· 비슷하게 움직이는 것끼리 모아 배치</span></h2>
              <CorrLegend />
              {d.series.length >= 2
                ? <Heatmap labels={d.series.map((s) => s.label)} matrix={d.matrix} order={d.order} selected={sel}
                           onSelect={(i, j) => setSel([i, j])} />
                : <div className="empty">비교할 시리즈가 2개 이상 필요합니다.</div>}
              <details className="table-view">
                <summary>표로 보기</summary>
                <div className="table-wrap">
                  <table>
                    <thead><tr><th>#</th><th>시리즈</th>{d.order.map((_, k) => <th key={k} className="num">{k + 1}</th>)}</tr></thead>
                    <tbody>{d.order.map((oi, k) => (
                      <tr key={oi}><td>{k + 1}</td><td className="nowrap">{d.series[oi].label}</td>
                        {d.order.map((oj) => <td key={oj} className="num">{oi === oj ? "—" : d.matrix[oi][oj]?.toFixed(2) ?? "-"}</td>)}</tr>
                    ))}</tbody>
                  </table>
                </div>
              </details>
              {d.excluded.length > 0 && (
                <details className="table-view">
                  <summary>제외된 시리즈 {d.excluded.length}개</summary>
                  <ul className="summary">{d.excluded.map((x) => <li key={x.id}>{x.label} — {x.reason}</li>)}</ul>
                </details>
              )}
            </div>
            <div className="card" style={{ padding: 0 }}>
              <h2 style={{ padding: "16px 18px 0" }}>상관이 큰 쌍 <span className="sub">· 클릭하면 비교</span></h2>
              <PairsTable pairs={d.top_pairs} onPick={(p) => {
                const ia = d.series.findIndex((s) => s.id === p.a), ib = d.series.findIndex((s) => s.id === p.b);
                setSel([ia, ib]);
              }} selected={pair} />
            </div>
          </div>
          {pair && <PairDetail key={pair.join("|")} a={pair[0]} b={pair[1]} hours={hours} res={res} diff={diff} daily={daily}
                               labels={[d.series[sel![0]].label, d.series[sel![1]].label]} />}
        </>
      )}
      {!d && !run.isPending && !run.error && <div className="empty">에셋이나 시리즈를 고르고 분석을 누르세요.</div>}
    </>
  );
}

function PairsTable({ pairs, onPick, selected }: { pairs: TopPair[]; onPick: (p: TopPair) => void; selected: readonly [string, string] | null }) {
  if (!pairs.length) return <div className="empty">계산된 쌍이 없습니다.</div>;
  return (
    <div className="table-wrap" style={{ maxHeight: 460 }}>
      <table>
        <thead><tr><th>시리즈 A</th><th>시리즈 B</th><th className="num">r</th><th>유의성</th><th>지연</th></tr></thead>
        <tbody>
          {pairs.map((p) => {
            const on = selected && ((selected[0] === p.a && selected[1] === p.b) || (selected[0] === p.b && selected[1] === p.a));
            return (
              <tr key={p.a + p.b} onClick={() => onPick(p)} style={{ cursor: "pointer", background: on ? "var(--accent-soft)" : undefined }}>
                <td>{p.a_label}{p.same_parent && <div className="sub">같은 상위</div>}</td>
                <td>{p.b_label}</td>
                <td className="num"><RCell r={p.r} /></td>
                <td title={`p=${p.p.toExponential(1)}, q=${p.q.toExponential(1)}, 유효 표본 ${p.n_eff} (전체 ${p.n})`}>
                  {p.significant ? <Status kind="good">유의</Status> : <span className="sub nowrap">불확실</span>}
                  <div className="sub nowrap">{p.q < 0.001 ? "q<0.001" : `q=${p.q.toFixed(3)}`}</div>
                </td>
                <td className="nowrap">{fmtLag(p.lag_seconds)}{p.lag_buckets !== 0 && p.r_at_lag != null && <div className="sub">그때 r={p.r_at_lag.toFixed(2)}</div>}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function PairDetail({ a, b, hours, res, diff, daily, labels }: { a: string; b: string; hours: number; res: string; diff: boolean; daily: boolean; labels: string[] }) {
  const q = useQuery({
    queryKey: ["pair", a, b, hours, res, diff, daily],
    queryFn: () => api<PairResp>("/api/analysis/pair", { method: "POST", body: JSON.stringify({ a, b, hours, resolution: res, difference: diff, remove_daily: daily }) }),
  });
  return (
    <div className="card">
      <h2>두 시리즈 비교 <span className="sub">· {labels[0]} ↔ {labels[1]}</span></h2>
      {q.isLoading && <Loading />}
      {q.error && <ErrorBox error={q.error} />}
      {q.data?.error && <div className="banner warning">{q.data.error}</div>}
      {q.data && !q.data.error && (
        <div className="grid two" style={{ alignItems: "start" }}>
          <div><ZOverlay ts={q.data.ts} z={q.data.z} labels={q.data.labels} /></div>
          <div>
            <div className="sub" style={{ marginBottom: 4 }}>
              지연별 상관 — 양수면 <b>{labels[1]}</b> 이(가) 뒤따름. 최적: <b>{fmtLag(q.data.lag_seconds)}</b>
              {q.data.r_at_lag != null && <> (r={q.data.r_at_lag.toFixed(3)})</>}
            </div>
            <LagCurve curve={q.data.lag_curve} best={q.data.lag_buckets} bucketMs={q.data.bucket_ms} />
            {q.data.bucket_ms >= 60_000 && <div className="sub">초 단위 지연은 1분 해상도로는 보이지 않습니다. 6시간 이내에서 1초 해상도로 다시 보세요.</div>}
          </div>
        </div>
      )}
    </div>
  );
}

// -------------------------------------------------------------------------- 상관 변화
function EventsTab({ onOpen }: { onOpen: (p: Preset) => void }) {
  const [all, setAll] = useState(false);
  const ev = useQuery({ queryKey: ["corr-events", all], queryFn: () => api<CorrEvent[]>(`/api/analysis/events?include_resolved=${all}`) });
  return (
    <div className="card" style={{ padding: 0 }}>
      <div style={{ padding: "16px 18px 0" }}>
        <p className="help">평소(기준 기간의 하루별 상관 중앙값)에는 함께 움직이던 같은 에셋·같은 의미의 센서가 최근 24시간 따로 움직이면 알립니다.
          한 센서만 이탈하면 <b>단독 이탈</b>(센서 고장·위치 이동 의심), 묶음 전체가 바뀌면 <b>묶음 변화</b>(공정·환경 변화 가능성)입니다. 하루 한 번 점검합니다.</p>
        <label className="sub"><input type="checkbox" checked={all} onChange={(e) => setAll(e.target.checked)} /> 해소된 것도 보기</label>
      </div>
      {ev.isLoading && <Loading />}
      {ev.error && <ErrorBox error={ev.error} />}
      {ev.data && !ev.data.length && <div className="empty">감지된 상관 변화가 없습니다.</div>}
      {!!ev.data?.length && (
        <div className="table-wrap">
          <table>
            <thead><tr><th>유형</th><th>대상</th><th>의미</th><th className="num">평소 r</th><th className="num">최근 r</th><th>내용</th><th>감지</th><th /></tr></thead>
            <tbody>{ev.data.map((e) => (
              <tr key={e.id}>
                <td>{e.resolved_ms ? <Status kind="good">해소</Status> : <Status kind="warning">{e.pattern === "SINGLE" ? "단독 이탈" : "묶음 변화"}</Status>}</td>
                <td><Link to={`/entities/${e.entity_id}`}>{e.entity}</Link>{e.key && <div className="sub mono">{e.key}</div>}</td>
                <td>{e.semantic_ko}<div className="sub">{e.parent}</div></td>
                <td className="num"><RCell r={e.r_base} /></td>
                <td className="num"><RCell r={e.r_now} /></td>
                <td style={{ minWidth: 260 }}>{e.message}</td>
                <td className="nowrap">{fmtAgo(e.first_detected_ms)}<div className="sub">최근 {fmtAgo(e.last_detected_ms)}</div></td>
                <td><button onClick={() => onOpen({ asset_id: e.parent_id, semantics: [e.semantic], hours: 168 })}>분석 열기</button></td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      )}
    </div>
  );
}

// -------------------------------------------------------------------------- 중복·공백
function RedundancyTab({ onOpen }: { onOpen: (p: Preset) => void }) {
  const red = useQuery({ queryKey: ["redundancy"], queryFn: () => api<RedundantPair[]>("/api/analysis/redundancy") });
  const gaps = useQuery({ queryKey: ["gaps"], queryFn: () => api<GapRow[]>("/api/analysis/gaps") });
  const meta = useMeta();
  const semKo = (s: string) => meta.data?.semantics[s]?.ko ?? s;
  return (
    <div className="grid" style={{ gap: 14, gridTemplateColumns: "minmax(0, 1fr)" }}>
      <div className="card" style={{ padding: 0 }}>
        <div style={{ padding: "16px 18px 0" }}>
          <h2>중복 센서 후보</h2>
          <p className="help">같은 에셋 아래 같은 의미의 두 센서가 1분 값 기준으로 사실상 같은 값을 내면(잔차 비율 5% 이하) 표시합니다.
            예비용 이중화인지, 하나를 줄여도 되는지 검토하세요. 배터리·신호 세기 같은 장치 상태 값은 제외합니다.</p>
        </div>
        {red.isLoading && <Loading />}
        {red.error && <ErrorBox error={red.error} />}
        {red.data && !red.data.length && <div className="empty">중복으로 보이는 센서가 없습니다.</div>}
        {!!red.data?.length && (
          <div className="table-wrap">
            <table>
              <thead><tr><th>센서 A</th><th>센서 B</th><th>의미</th><th>상위</th><th className="num">평소 r</th><th className="num">잔차 비율</th><th /></tr></thead>
              <tbody>{red.data.map((p) => (
                <tr key={p.a_id + p.key_a + p.b_id + p.key_b}>
                  <td><Link to={`/entities/${p.a_id}`}>{p.a}</Link> <span className="sub mono">{p.key_a}</span></td>
                  <td><Link to={`/entities/${p.b_id}`}>{p.b}</Link> <span className="sub mono">{p.key_b}</span></td>
                  <td>{semKo(p.semantic)}</td>
                  <td>{p.parent}</td>
                  <td className="num"><RCell r={p.r_base} /></td>
                  <td className="num">{(p.residual * 100).toFixed(1)}%</td>
                  <td><button onClick={() => onOpen({ series: [`${p.a_id}:${p.key_a}`, `${p.b_id}:${p.key_b}`], hours: 24 })}>비교</button></td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        )}
      </div>
      <div className="card" style={{ padding: 0 }}>
        <div style={{ padding: "16px 18px 0" }}>
          <h2>측정 공백</h2>
          <p className="help">같은 상위 아래 같은 프로파일 형제의 60% 이상이 측정하는 항목이 빠진 디바이스(또는 하위 전체에 없는 에셋)입니다.</p>
        </div>
        {gaps.isLoading && <Loading />}
        {gaps.error && <ErrorBox error={gaps.error} />}
        {gaps.data && !gaps.data.length && <div className="empty">측정 공백이 없습니다.</div>}
        {!!gaps.data?.length && (
          <div className="table-wrap">
            <table>
              <thead><tr><th>엔티티</th><th>프로파일</th><th>상위</th><th>빠진 측정</th><th>내용</th></tr></thead>
              <tbody>{gaps.data.map((g) => (
                <tr key={g.entity_id + g.semantic}>
                  <td><Link to={`/entities/${g.entity_id}`}>{g.entity}</Link></td>
                  <td>{g.profile ?? "-"}</td>
                  <td>{g.parent}</td>
                  <td><b>{semKo(g.semantic)}</b></td>
                  <td>{g.message}</td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

// -------------------------------------------------------------------------- 내보내기
function ExportTab() {
  const series = useSeries();
  const meta = useMeta();
  const [picked, setPicked] = useState<string[]>([]);
  const [filter, setFilter] = useState("");
  const [hours, setHours] = useState(168);
  const [res, setRes] = useState("10m");
  const [fmt, setFmt] = useState("csv");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  const semKo = (s: string) => (s === "unknown" ? "의미 모름" : meta.data?.semantics[s]?.ko ?? s);
  const shown = (series.data ?? []).filter((s) => !filter || s.label.toLowerCase().includes(filter.toLowerCase()) || (s.parent ?? "").toLowerCase().includes(filter.toLowerCase()));
  const params = new URLSearchParams({ series: picked.join(","), hours: String(hours), resolution: res, fmt });

  const download = async () => {
    setBusy(true);
    setErr(null);
    try {
      const r = await fetch(`/api/timeseries/export?${params}`, { headers: { Authorization: `Bearer ${getToken()}` } });
      if (!r.ok) {
        let m = r.statusText;
        try { m = (await r.json()).detail ?? m; } catch { /* 본문 없음 */ }
        throw new ApiError(r.status, m);
      }
      const blob = await r.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `thinglens-${res}-${hours}h.${fmt}`;
      a.click();
      URL.revokeObjectURL(a.href);
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="card">
      <h2>분석용 데이터셋 내보내기</h2>
      <p className="help">선택한 시리즈를 같은 시간 격자(버킷 평균)에 맞춘 표로 받습니다. 행 = 시각, 열 = 시리즈. 빈칸은 그 구간에 값이 없다는 뜻입니다.
        캐시에서 만들므로 ThingsBoard에 부하가 없습니다. 내보내기는 감사 기록에 남습니다.</p>
      <div className="form-grid" style={{ marginBottom: 10 }}>
        <label>기간
          <select value={hours} onChange={(e) => { const h = Number(e.target.value); setHours(h); if (h > 6 && (res === "1s" || res === "10s")) setRes("1m"); }}>
            {PERIODS.map(([h, l]) => <option key={h} value={h}>최근 {l}</option>)}
          </select>
        </label>
        <label>해상도
          <select value={res} onChange={(e) => setRes(e.target.value)}>
            {RES.map(([k, l]) => <option key={k} value={k} disabled={(k === "1s" || k === "10s") && hours > 6}>{l}</option>)}
          </select>
        </label>
        <label>형식
          <select value={fmt} onChange={(e) => setFmt(e.target.value)}>
            <option value="csv">CSV (엑셀)</option>
            <option value="parquet">Parquet (pandas·DuckDB)</option>
          </select>
        </label>
        <div><button className="primary" disabled={!picked.length || busy} onClick={download}>{busy ? "만드는 중…" : `${picked.length}개 시리즈 받기`}</button></div>
      </div>
      {!!err && <ErrorBox error={err} />}
      <div className="filters" style={{ marginBottom: 6 }}>
        <input placeholder="이름·키·상위 에셋으로 찾기" value={filter} onChange={(e) => setFilter(e.target.value)} />
        <button type="button" onClick={() => setPicked([...new Set([...picked, ...shown.map((s) => s.id)])])}>보이는 것 모두 선택</button>
        {picked.length > 0 && <button type="button" onClick={() => setPicked([])}>선택 해제</button>}
      </div>
      <div className="pick">
        {series.isLoading && <Loading />}
        {shown.map((s) => (
          <label key={s.id}>
            <input type="checkbox" checked={picked.includes(s.id)}
                   onChange={(e) => setPicked(e.target.checked ? [...picked, s.id] : picked.filter((x) => x !== s.id))} />
            {s.label} <span className="sub">{semKo(s.semantic)}{s.unit ? ` (${s.unit})` : ""}{s.parent ? ` · ${s.parent}` : ""}</span>
          </label>
        ))}
      </div>
      <details className="table-view" style={{ marginTop: 10 }}>
        <summary>Python에서 바로 받기</summary>
        <pre className="mono" style={{ whiteSpace: "pre-wrap", background: "var(--surface-2)", padding: 10, borderRadius: 6 }}>{`import io, pandas as pd, requests
tok = requests.post(URL + "/api/auth/login", json={"login": "...", "password": "..."}).json()["token"]
r = requests.get(URL + "/api/timeseries/export", params=${JSON.stringify(Object.fromEntries(new URLSearchParams({ series: picked.slice(0, 3).join(",") || "<entity_id>:<key>", hours: String(hours), resolution: res, fmt: "parquet" })))},
                 headers={"Authorization": "Bearer " + tok})
df = pd.read_parquet(io.BytesIO(r.content))   # 예제 노트북: notebooks/thinglens_example.ipynb`}</pre>
      </details>
    </div>
  );
}
