import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, getToken, type ConsResp, type ConsRules, type NamingProposal, type TemplatesResp, type User } from "../api";
import { ErrorBox, Loading, SeverityLabel, Tile } from "../components/bits";

type Tab = "issues" | "naming" | "templates" | "rules";

async function download(kind: "issues" | "renames") {
  // 인증 헤더가 필요해 링크 대신 fetch 로 받아 저장
  const res = await fetch(`/api/consistency/export.csv?kind=${kind}`, { headers: { Authorization: `Bearer ${getToken()}` } });
  const blob = await res.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `thinglens-${kind}.csv`;
  a.click();
  URL.revokeObjectURL(a.href);
}

export default function Consistency({ user }: { user: User }) {
  const [tab, setTab] = useState<Tab>("issues");
  const c = useQuery({ queryKey: ["consistency"], queryFn: () => api<ConsResp>("/api/consistency") });
  const n = useQuery({ queryKey: ["naming"], queryFn: () => api<NamingProposal[]>("/api/naming/proposals") });
  if (c.isLoading) return <Loading />;
  if (c.error) return <ErrorBox error={c.error} />;
  const d = c.data!;
  const pending = n.data?.filter((p) => p.status === "PROPOSED").length ?? 0;
  return (
    <>
      <div className="page-head">
        <div>
          <h1>속성 정합성</h1>
          <div className="sub">상위 에셋과 맞지 않는 속성, 같은 프로파일에서 빠진 키, 좌표 이상, 장기 미통신을 찾고 표준 키 이름을 제안합니다.</div>
        </div>
      </div>
      <div className="grid tiles" style={{ marginBottom: 14 }}>
        {Object.entries(d.type_ko).map(([k, ko]) => <Tile key={k} label={ko} value={d.by_type[k] ?? 0} />)}
      </div>
      <div className="tabs" role="tablist">
        {([["issues", `이슈 ${d.issues.length}`], ["naming", `표준 키 이름${pending ? ` · 결정 대기 ${pending}` : ""}`],
          ["templates", "프로파일 템플릿"], ["rules", "규칙 설정"]] as [Tab, string][]).map(([t, l]) => (
          <button key={t} role="tab" aria-selected={tab === t} className={tab === t ? "on" : ""} onClick={() => setTab(t)}>{l}</button>
        ))}
      </div>
      {tab === "issues" && <Issues d={d} />}
      {tab === "naming" && <Naming props={n.data} loading={n.isLoading} canEdit={user.role !== "CUSTOMER_VIEWER"} />}
      {tab === "templates" && <Templates />}
      {tab === "rules" && <Rules rules={d.rules} canEdit={user.role === "ADMIN"} />}
    </>
  );
}

function Issues({ d }: { d: ConsResp }) {
  const [type, setType] = useState("");
  const rows = d.issues.filter((i) => !type || i.type === type);
  return (
    <>
      <div className="filters">
        <select value={type} onChange={(e) => setType(e.target.value)} aria-label="이슈 종류">
          <option value="">전체 종류</option>
          {Object.entries(d.type_ko).map(([k, ko]) => <option key={k} value={k}>{ko} ({d.by_type[k] ?? 0})</option>)}
        </select>
        <span className="sub">{rows.length}건</span>
        <button onClick={() => download("issues")}>CSV 내보내기</button>
      </div>
      <div className="card" style={{ padding: 0 }}>
        <div className="table-wrap" style={{ maxHeight: 560 }}>
          <table>
            <thead><tr><th>심각도</th><th>종류</th><th>엔티티</th><th>키</th><th>내용</th></tr></thead>
            <tbody>
              {rows.map((i, k) => (
                <tr key={k}><td><SeverityLabel s={i.severity} /></td><td className="nowrap">{i.type_ko}</td>
                  <td><Link to={`/entities/${i.entity_id}`}>{i.entity_name}</Link></td><td className="mono">{i.key ?? ""}</td><td>{i.message}</td></tr>
              ))}
              {!rows.length && <tr><td colSpan={5} className="empty">해당하는 이슈가 없습니다</td></tr>}
            </tbody>
          </table>
        </div>
      </div>
    </>
  );
}

function Naming({ props, loading, canEdit }: { props?: NamingProposal[]; loading: boolean; canEdit: boolean }) {
  const qc = useQueryClient();
  const decide = useMutation({
    mutationFn: (b: { id: string; status: string; proposed_key?: string; proposed_unit?: string | null }) =>
      api("/api/naming/decisions", { method: "POST", body: JSON.stringify(b) }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["naming"] }),
  });
  if (loading) return <Loading />;
  const accepted = props?.filter((p) => p.status === "ACCEPTED").length ?? 0;
  return (
    <>
      <div className="filters">
        <span className="sub">같은 의미인데 이름이 다른 키를 하나로 맞추는 제안입니다. ThingLens 는 TB를 바꾸지 않습니다 — 채택한 변경 목록을 내보내 TB에서 적용하세요.</span>
        <button onClick={() => download("renames")} disabled={!accepted}>채택한 변경 목록 CSV ({accepted})</button>
      </div>
      <div className="grid two">
        {props?.map((p) => <ProposalCard key={p.id} p={p} canEdit={canEdit} onDecide={(b) => decide.mutate(b)} busy={decide.isPending} />)}
        {!props?.length && <div className="card empty">이름이 다른 같은 의미의 키가 없습니다</div>}
      </div>
    </>
  );
}

function ProposalCard({ p, canEdit, onDecide, busy }: { p: NamingProposal; canEdit: boolean; busy: boolean; onDecide: (b: { id: string; status: string; proposed_key?: string; proposed_unit?: string | null }) => void }) {
  const [key, setKey] = useState(p.proposed_key);
  const [unit, setUnit] = useState(p.proposed_unit ?? "");
  useEffect(() => { setKey(p.proposed_key); setUnit(p.proposed_unit ?? ""); }, [p.proposed_key, p.proposed_unit]);
  const badge = p.status === "ACCEPTED" ? <span className="badge sem-confirmed">✓ 채택 ({p.decided_by})</span>
    : p.status === "DISMISSED" ? <span className="badge">보류 ({p.decided_by})</span> : <span className="badge sem-review">? 결정 대기</span>;
  return (
    <div className="card">
      <h2>{p.label} {badge}</h2>
      <table><tbody>
        {p.variants.map((v) => (
          <tr key={v.key}><td className="mono">{v.key}{v.key === p.proposed_key ? <span className="sub"> ← 표준</span> : null}</td>
            <td className="num">{v.entities}개</td><td className="sub">{v.profiles.join(", ")}{v.units?.length ? ` · ${v.units.join(", ")}` : ""}</td></tr>
        ))}
      </tbody></table>
      {p.unit_mixed && <div className="banner warning" style={{ marginTop: 8 }}>단위가 섞여 있습니다. 이름을 맞출 때 값 변환도 필요합니다.</div>}
      <div className="sub" style={{ marginTop: 8 }}>변경 대상 {p.renames.length}개: {p.renames.slice(0, 6).map((r) => `${r.entity_name ?? r.entity_id.slice(0, 8)} (${r.from})`).join(", ")}{p.renames.length > 6 ? " …" : ""}</div>
      {canEdit && (
        <div className="editor">
          <label className="sub">표준 이름 <input className="mono" value={key} onChange={(e) => setKey(e.target.value)} style={{ width: 150 }} aria-label="표준 키 이름" /></label>
          {p.kind === "TS" && <label className="sub">단위 <input value={unit} onChange={(e) => setUnit(e.target.value)} style={{ width: 70 }} aria-label="표준 단위" /></label>}
          <button className="primary" disabled={busy || !key.trim()} onClick={() => onDecide({ id: p.id, status: "ACCEPTED", proposed_key: key, proposed_unit: unit || null })}>채택</button>
          {p.status !== "DISMISSED" && <button disabled={busy} onClick={() => onDecide({ id: p.id, status: "DISMISSED" })}>보류</button>}
          {p.status !== "PROPOSED" && <button disabled={busy} onClick={() => onDecide({ id: p.id, status: "PROPOSED" })}>결정 취소</button>}
        </div>
      )}
    </div>
  );
}

function Templates() {
  const t = useQuery({ queryKey: ["templates"], queryFn: () => api<TemplatesResp>("/api/consistency/templates") });
  if (t.isLoading) return <Loading />;
  const r = t.data!.rules;
  return (
    <>
      <div className="sub" style={{ marginBottom: 10 }}>프로파일별로 엔티티가 가진 키의 보유율입니다. 보유율 {Math.round(r.coverage_threshold * 100)}% 이상(엔티티 {r.coverage_min_entities}개 이상인 프로파일)은 '필수'로 보고, 없는 엔티티를 이슈로 표시합니다.</div>
      <div className="grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(460px, 1fr))" }}>
        {t.data!.profiles.filter((p) => p.keys.length).map((p) => (
          <div className="card" key={p.profile} style={{ padding: 0 }}>
            <h2 style={{ padding: "16px 18px 0" }}>{p.profile.replace(":", " · ")} <span className="sub">엔티티 {p.entities}</span></h2>
            <div className="table-wrap" style={{ maxHeight: 300 }}>
              <table>
                <thead><tr><th>구분</th><th>키</th><th>보유율</th><th /></tr></thead>
                <tbody>
                  {p.keys.map((k) => {
                    const [kind, name] = k.key.split(":");
                    return (
                      <tr key={k.key}><td className="sub nowrap">{kind === "TS" ? "텔레메트리" : "속성"}</td><td className="mono" style={{ overflowWrap: "anywhere" }}>{name}</td>
                        <td className="nowrap"><span className="conf"><span className="conf-bar"><span style={{ width: `${k.coverage * 100}%` }} /></span><span className="sub">{k.have}/{k.total}</span></span></td>
                        <td>{k.required ? <span className="badge sem-confirmed">필수</span> : null}</td></tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        ))}
      </div>
    </>
  );
}

function Rules({ rules, canEdit }: { rules: ConsRules; canEdit: boolean }) {
  const qc = useQueryClient();
  const [f, setF] = useState({ ...rules, inherit_text: rules.inherit_keys.join(", ") });
  const save = useMutation({
    mutationFn: () => api("/api/consistency/rules", { method: "PUT", body: JSON.stringify({
      inherit_keys: f.inherit_text.split(",").map((s) => s.trim()).filter(Boolean), coverage_threshold: Number(f.coverage_threshold),
      coverage_min_entities: Number(f.coverage_min_entities), coord_max_km: Number(f.coord_max_km), inactive_days: Number(f.inactive_days) }) }),
    onSuccess: () => qc.invalidateQueries(),
  });
  const num = (k: keyof ConsRules, label: string, step: string, hint: string) => (
    <label style={{ display: "grid", gap: 4 }}><span>{label} <span className="sub">{hint}</span></span>
      <input type="number" step={step} value={f[k] as number} disabled={!canEdit} onChange={(e) => setF({ ...f, [k]: e.target.value as unknown as number })} /></label>
  );
  return (
    <div className="card" style={{ maxWidth: 640, display: "grid", gap: 12 }}>
      <label style={{ display: "grid", gap: 4 }}><span>상위와 값이 같아야 하는 속성 키 <span className="sub">쉼표로 구분</span></span>
        <input value={f.inherit_text} disabled={!canEdit} onChange={(e) => setF({ ...f, inherit_text: e.target.value })} /></label>
      {num("coverage_threshold", "필수 키 보유율 기준", "0.05", "0.5 ~ 1")}
      {num("coverage_min_entities", "필수 키 판단 최소 엔티티 수", "1", "프로파일 엔티티가 이보다 적으면 판단 안 함")}
      {num("coord_max_km", "상위 에셋과 최대 거리 (km)", "0.1", "")}
      {num("inactive_days", "장기 미통신 기준 (일)", "1", "활동·데이터가 이보다 오래 없으면")}
      {canEdit ? <div className="actions"><button className="primary" onClick={() => save.mutate()} disabled={save.isPending}>저장</button>{save.isSuccess && <span className="sub">저장했습니다</span>}</div>
        : <div className="sub">규칙은 관리자만 바꿀 수 있습니다.</div>}
      {save.error && <ErrorBox error={save.error} />}
    </div>
  );
}
