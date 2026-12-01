import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { fmtTime } from "../format";

// 상관 분석용 차트 3종 (외부 라이브러리 없이 SVG).
// - Heatmap: 상관 행렬. 발산형 색 (음 = 파랑, 0 = 회색, 양 = 빨강). 칸마다 툴팁, 클릭하면 쌍 선택.
// - ZOverlay: 두 시리즈를 표준화(z)해 한 축에 겹쳐 그림 (단위가 달라도 모양 비교, 이중 축 사용 안 함).
// - LagCurve: 지연별 상관 곡선 + 최적 지연 표시.

function useWidth(min = 240): [React.RefObject<HTMLDivElement | null>, number] {
  const ref = useRef<HTMLDivElement>(null);
  const [w, setW] = useState(600);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const ro = new ResizeObserver(([e]) => setW(Math.max(min, e.contentRect.width)));
    ro.observe(el);
    return () => ro.disconnect();
  }, [min]);
  return [ref, w];
}

function useDark(): boolean {
  const q = typeof window !== "undefined" && window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  const read = () => {
    const t = document.documentElement.dataset.theme;
    return t === "dark" || (t !== "light" && !!q?.matches);
  };
  const [dark, setDark] = useState(read);
  useEffect(() => {
    if (!q) return;
    const on = () => setDark(read());
    q.addEventListener("change", on);
    return () => q.removeEventListener("change", on);
  });
  return dark;
}

// 발산형 색: 양 끝은 같은 밝기의 파랑/빨강, 가운데는 무채색 회색 (모드별로 따로 지정)
const DIV = {
  light: { mid: [239, 239, 239], neg: [28, 92, 171], pos: [192, 48, 47] },
  dark: { mid: [56, 56, 56], neg: [95, 160, 238], pos: [239, 111, 111] },
};

export function corrColor(r: number | null, dark: boolean): string {
  const p = dark ? DIV.dark : DIV.light;
  if (r == null || Number.isNaN(r)) return "transparent";
  const t = Math.min(1, Math.abs(r)) ** 0.85;
  const end = r < 0 ? p.neg : p.pos;
  const c = p.mid.map((m, i) => Math.round(m + (end[i] - m) * t));
  return `rgb(${c[0]} ${c[1]} ${c[2]})`;
}

function inkOn(r: number | null, dark: boolean): string {
  // 진한 칸 위 글자는 흰색, 연한 칸은 기본 글자색
  if (r == null) return "var(--text-muted)";
  return Math.abs(r) > 0.55 && !dark ? "#fff" : Math.abs(r) > 0.7 && dark ? "#111" : "var(--text-primary)";
}

export function CorrLegend() {
  const dark = useDark();
  const stops = [-1, -0.5, 0, 0.5, 1];
  return (
    <div className="corr-legend" aria-label="색 범례: 파랑은 음의 상관, 회색은 상관 없음, 빨강은 양의 상관">
      <span>−1 반대로 움직임</span>
      <span className="bar" style={{ background: `linear-gradient(90deg, ${stops.map((s) => corrColor(s, dark)).join(", ")})` }} />
      <span>+1 함께 움직임</span>
    </div>
  );
}

interface HeatProps {
  labels: string[];
  matrix: (number | null)[][];
  order: number[];
  selected?: [number, number] | null;
  onSelect?: (i: number, j: number) => void;
}

export function Heatmap({ labels, matrix, order, selected, onSelect }: HeatProps) {
  const [ref, width] = useWidth(280);
  const dark = useDark();
  const [hover, setHover] = useState<{ i: number; j: number; x: number; y: number } | null>(null);
  const n = order.length;
  const labelW = Math.min(220, Math.max(110, width * 0.3));
  const cell = Math.max(10, Math.min(36, Math.floor((width - labelW - 8) / Math.max(1, n))));
  const showNum = cell >= 30;
  const top = 22;
  const h = top + cell * n;

  return (
    <div className="chart" ref={ref}>
      <svg height={h} role="img" aria-label={`상관 행렬 ${n}×${n}. 칸에 마우스를 올리면 값, 클릭하면 두 시리즈 비교`}>
        {order.map((o, k) => (
          <text key={`c${o}`} x={labelW + k * cell + cell / 2} y={top - 7} textAnchor="middle" className="hm-idx">{k + 1}</text>
        ))}
        {order.map((oi, ri) => (
          <g key={`r${oi}`}>
            <text x={labelW - 6} y={top + ri * cell + cell / 2 + 4} textAnchor="end" className="hm-label">
              <tspan className="hm-idx">{ri + 1} </tspan>{labels[oi].length > 30 ? labels[oi].slice(0, 29) + "…" : labels[oi]}
            </text>
            {order.map((oj, ci) => {
              const r = matrix[oi][oj];
              const sel = selected && ((selected[0] === oi && selected[1] === oj) || (selected[0] === oj && selected[1] === oi));
              return (
                <g key={oj}>
                  <rect x={labelW + ci * cell + 1} y={top + ri * cell + 1} width={cell - 2} height={cell - 2} rx={2}
                        fill={oi === oj ? "var(--surface-2)" : corrColor(r, dark)}
                        stroke={sel ? "var(--text-primary)" : "none"} strokeWidth={2}
                        style={{ cursor: oi !== oj && onSelect ? "pointer" : "default" }}
                        onMouseEnter={() => setHover({ i: oi, j: oj, x: labelW + ci * cell + cell, y: top + ri * cell })}
                        onMouseLeave={() => setHover(null)}
                        onClick={() => oi !== oj && onSelect?.(oi, oj)} />
                  {showNum && oi !== oj && r != null && (
                    <text x={labelW + ci * cell + cell / 2} y={top + ri * cell + cell / 2 + 4} textAnchor="middle"
                          className="hm-num" fill={inkOn(r, dark)} pointerEvents="none">{r.toFixed(2).replace("0.", ".")}</text>
                  )}
                </g>
              );
            })}
          </g>
        ))}
      </svg>
      {hover && hover.i !== hover.j && (
        <div className="tooltip" style={{ left: Math.min(hover.x + 6, width - 220), top: hover.y }}>
          <div>{labels[hover.i]}</div>
          <div>{labels[hover.j]}</div>
          <div><b>r = {matrix[hover.i][hover.j]?.toFixed(3) ?? "계산 불가"}</b> <span className="t">· 클릭하면 비교</span></div>
        </div>
      )}
      {hover && hover.i === hover.j && (
        <div className="tooltip" style={{ left: Math.min(hover.x + 6, width - 220), top: hover.y }}>{labels[hover.i]}</div>
      )}
    </div>
  );
}

const PAD = { top: 12, right: 10, bottom: 24, left: 38 };

export function ZOverlay({ ts, z, labels, height = 220 }: { ts: number[]; z: (number | null)[][]; labels: string[]; height?: number }) {
  const [ref, width] = useWidth();
  const [hover, setHover] = useState<number | null>(null);
  const all = z.flat().filter((v): v is number => v != null);
  const lim = Math.max(2, Math.ceil(Math.max(...all.map(Math.abs), 0)));
  const w = width - PAD.left - PAD.right;
  const h = height - PAD.top - PAD.bottom;
  const t0 = ts[0], t1 = ts[ts.length - 1] || t0 + 1;
  const x = (t: number) => PAD.left + ((t - t0) / (t1 - t0 || 1)) * w;
  const y = (v: number) => PAD.top + (1 - (v + lim) / (2 * lim)) * h;
  const path = (row: (number | null)[]) => {
    let d = "", pen = false;
    row.forEach((v, i) => {
      if (v == null) { pen = false; return; }
      d += `${pen ? "L" : "M"}${x(ts[i]).toFixed(1)},${y(v).toFixed(1)}`;
      pen = true;
    });
    return d;
  };
  const ticks = [0, 0.25, 0.5, 0.75, 1].map((f) => t0 + (t1 - t0) * f);
  const span = t1 - t0;
  const pad = (n: number) => String(n).padStart(2, "0");
  const fmtT = (t: number) => {
    const d = new Date(t);
    if (span > 2 * 86_400_000) return `${d.getMonth() + 1}/${d.getDate()} ${pad(d.getHours())}시`;
    return `${pad(d.getHours())}:${pad(d.getMinutes())}${span < 3_600_000 ? `:${pad(d.getSeconds())}` : ""}`;
  };
  const onMove = (e: React.MouseEvent<SVGRectElement>) => {
    const r = e.currentTarget.getBoundingClientRect();
    const t = t0 + ((e.clientX - r.left) / r.width) * (t1 - t0);
    let lo = 0, hi = ts.length - 1;
    while (lo < hi) { const m = (lo + hi) >> 1; if (ts[m] < t) lo = m + 1; else hi = m; }
    setHover(lo);
  };
  const colors = ["var(--series-1)", "var(--series-2)"];
  return (
    <div className="chart" ref={ref}>
      <div className="legend" style={{ marginTop: 0, marginBottom: 4 }}>
        {labels.map((l, i) => <span key={l}><span className="swatch" style={{ background: colors[i] }} />{l}</span>)}
        <span className="sub">세로축: 표준화 값 (z, 평균 0·표준편차 1)</span>
      </div>
      <svg height={height} role="img" aria-label={`${labels.join("과 ")}의 표준화 값 추이`}>
        <g className="axis">
          {[-lim, 0, lim].map((v) => (
            <g key={v}>
              <line className="gridline" x1={PAD.left} x2={PAD.left + w} y1={y(v)} y2={y(v)} />
              <text x={PAD.left - 6} y={y(v) + 4} textAnchor="end">{v > 0 ? `+${v}` : v}</text>
            </g>
          ))}
          {ticks.map((t, i) => <text key={i} x={x(t)} y={height - 6} textAnchor={i === 0 ? "start" : i === 4 ? "end" : "middle"}>{fmtT(t)}</text>)}
        </g>
        {z.map((row, i) => <path key={i} d={path(row)} fill="none" stroke={colors[i]} strokeWidth={i ? 1.5 : 2} strokeLinejoin="round" opacity={0.9} />)}
        {hover != null && <line x1={x(ts[hover])} x2={x(ts[hover])} y1={PAD.top} y2={PAD.top + h} stroke="var(--border-strong)" />}
        {hover != null && z.map((row, i) => row[hover] != null && (
          <circle key={i} cx={x(ts[hover])} cy={y(row[hover]!)} r={4} fill={colors[i]} stroke="var(--surface-1)" strokeWidth={2} />
        ))}
        <rect x={PAD.left} y={PAD.top} width={w} height={h} fill="transparent" onMouseMove={onMove} onMouseLeave={() => setHover(null)} />
      </svg>
      {hover != null && (
        <div className="tooltip" style={{ left: Math.min(x(ts[hover]) + 10, width - 200), top: 24 }}>
          <div className="t">{fmtTime(ts[hover])}</div>
          {labels.map((l, i) => <div key={l}><span className="swatch" style={{ background: colors[i] }} />{l}: {z[i][hover] ?? "-"}</div>)}
        </div>
      )}
    </div>
  );
}

export function LagCurve({ curve, best, bucketMs, height = 160 }: { curve: { lag: number; r: number | null }[]; best: number; bucketMs: number; height?: number }) {
  const [ref, width] = useWidth();
  const [hover, setHover] = useState<number | null>(null);
  const L = Math.max(1, ...curve.map((c) => Math.abs(c.lag)));
  const w = width - PAD.left - PAD.right;
  const h = height - PAD.top - PAD.bottom;
  const x = (lag: number) => PAD.left + ((lag + L) / (2 * L)) * w;
  const y = (r: number) => PAD.top + (1 - (r + 1) / 2) * h;
  const unit = (lag: number) => {
    const s = (lag * bucketMs) / 1000;
    return Math.abs(s) < 120 ? `${s}초` : Math.abs(s) < 7200 ? `${Math.round(s / 60)}분` : `${(s / 3600).toFixed(1)}시간`;
  };
  let d = "", pen = false;
  for (const c of curve) {
    if (c.r == null) { pen = false; continue; }
    d += `${pen ? "L" : "M"}${x(c.lag).toFixed(1)},${y(c.r).toFixed(1)}`;
    pen = true;
  }
  const bestPt = curve.find((c) => c.lag === best);
  const hv = hover != null ? curve[hover] : null;
  return (
    <div className="chart" ref={ref}>
      <svg height={height} role="img" aria-label={`지연별 상관. 최적 지연 ${unit(best)}`}>
        <g className="axis">
          {[-1, 0, 1].map((v) => (
            <g key={v}>
              <line className="gridline" x1={PAD.left} x2={PAD.left + w} y1={y(v)} y2={y(v)} />
              <text x={PAD.left - 6} y={y(v) + 4} textAnchor="end">{v}</text>
            </g>
          ))}
          {[-L, 0, L].map((l) => <text key={l} x={x(l)} y={height - 6} textAnchor={l < 0 ? "start" : l > 0 ? "end" : "middle"}>{l === 0 ? "0" : unit(l)}</text>)}
          <line x1={x(0)} x2={x(0)} y1={PAD.top} y2={PAD.top + h} stroke="var(--border-strong)" strokeDasharray="3 3" />
        </g>
        <path d={d} fill="none" stroke="var(--series-1)" strokeWidth={2} strokeLinejoin="round" />
        {bestPt?.r != null && (
          <g>
            <circle cx={x(best)} cy={y(bestPt.r)} r={5} fill="var(--series-1)" stroke="var(--surface-1)" strokeWidth={2} />
            <text x={x(best) + (best > 0 ? -10 : 10)} y={y(bestPt.r) + (bestPt.r > 0.5 ? 16 : -9)} textAnchor={best > 0 ? "end" : "start"} className="hm-label">최적 {unit(best)}</text>
          </g>
        )}
        {hv?.r != null && <circle cx={x(hv.lag)} cy={y(hv.r)} r={4} fill="var(--surface-1)" stroke="var(--series-1)" strokeWidth={2} />}
        <rect x={PAD.left} y={PAD.top} width={w} height={h} fill="transparent"
              onMouseMove={(e) => {
                const r = e.currentTarget.getBoundingClientRect();
                const lag = Math.round(((e.clientX - r.left) / r.width) * 2 * L - L);
                setHover(curve.findIndex((c) => c.lag === lag));
              }}
              onMouseLeave={() => setHover(null)} />
      </svg>
      {hv && (
        <div className="tooltip" style={{ left: Math.min(x(hv.lag) + 10, width - 160), top: 10 }}>
          지연 {unit(hv.lag)} · r = {hv.r ?? "-"}
        </div>
      )}
    </div>
  );
}
