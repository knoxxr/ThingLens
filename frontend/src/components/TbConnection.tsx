import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, type TbConnection, type TbConnectionTest } from "../api";
import { fmtTime } from "../format";
import { ErrorBox, Loading, Status } from "./bits";

interface Form { url: string; username: string; password: string; verify_tls: boolean }

/** ThingsBoard 연결 설정 카드 (수집 상태 화면). 조회는 관리자·분석가, 변경·연결 시험은 관리자. */
export function TbConnectionCard({ isAdmin }: { isAdmin: boolean }) {
  const qc = useQueryClient();
  const conn = useQuery({ queryKey: ["tb-connection"], queryFn: () => api<TbConnection>("/api/tb-connection"), refetchInterval: 5_000 });
  const [form, setForm] = useState<Form | null>(null);
  const [tested, setTested] = useState<TbConnectionTest | null>(null);

  const body = () => JSON.stringify({ ...form, password: form?.password || null });
  const test = useMutation({
    mutationFn: () => api<TbConnectionTest>("/api/tb-connection/test", { method: "POST", body: body() }),
    onSuccess: setTested,
  });
  const save = useMutation({
    mutationFn: () => api<TbConnection>("/api/tb-connection", { method: "PUT", body: body() }),
    onSuccess: () => {
      setForm(null);
      setTested(null);
      qc.invalidateQueries({ queryKey: ["tb-connection"] });
      qc.invalidateQueries({ queryKey: ["scheduler"] });
    },
  });

  if (conn.isLoading) return <div className="card" style={{ marginBottom: 14 }}><Loading /></div>;
  if (conn.error) return <ErrorBox error={conn.error} />;
  const c = conn.data!;
  const configured = c.password_set && !!c.username && !c.error;

  const startEdit = () => {
    setTested(null);
    test.reset();
    save.reset();
    setForm({ url: c.url, username: c.username, password: "", verify_tls: c.verify_tls });
  };
  const edit = (patch: Partial<Form>) => {
    setTested(null); // 값을 바꾸면 이전 시험 결과는 의미 없음
    setForm((f) => (f ? { ...f, ...patch } : f));
  };
  const urlDiffers = !!form && form.url.trim().replace(/\/+$/, "") !== c.url;
  // 저장된 비밀번호는 저장된 주소로, 인증서 검증을 끄지 않은 채로만 보낸다 — 아니면 다시 입력 (서버도 같은 규칙으로 거부)
  const tlsWeakened = !!form && c.verify_tls && !form.verify_tls;
  const needPassword = !c.password_set || !!c.error || c.source === "env" || urlDiffers || tlsWeakened;
  const urlChanged = urlDiffers && c.has_data;

  const applied = !c.worker.alive
    ? <Status kind="warning">워커 꺼짐 — 워커를 시작하면 적용</Status>
    : c.worker.applied ? <Status kind="good">수집 워커에 적용됨</Status>
    : <Status kind="warning">적용 대기 — 워커가 몇 초 안에 반영</Status>;

  return (
    <>
      {!configured && !form && (
        <div className="banner critical">
          {c.error ?? "ThingsBoard 연결 설정이 없어 수집하지 못하고 있습니다."}
          {isAdmin ? " 아래 'ThingsBoard 연결'에서 입력하세요." : " 관리자에게 설정을 요청하세요."}
        </div>
      )}
      <div className="card" style={{ marginBottom: 14 }}>
        <div className="page-head" style={{ marginBottom: 10 }}>
          <h2 style={{ margin: 0 }}>ThingsBoard 연결{" "}
            <span className="badge" title={c.source === "ui" ? "화면에서 저장한 설정 (환경변수보다 우선)" : "서버 환경변수 TB_URL · TB_USERNAME · TB_PASSWORD"}>
              {c.source === "ui" ? "화면 설정" : "환경변수"}
            </span>
          </h2>
          {isAdmin && !form && <button onClick={startEdit}>수정</button>}
        </div>

        {!form ? (
          <dl className="kv">
            <dt>주소</dt><dd>{c.url || "-"}</dd>
            <dt>계정</dt><dd>{c.username || <span className="sub">없음</span>}</dd>
            <dt>비밀번호</dt><dd>{c.error ? <Status kind="critical">읽을 수 없음 — 다시 입력 필요</Status>
              : c.password_set ? "설정됨 (암호화 저장, 다시 표시하지 않음)" : <Status kind="critical">없음</Status>}</dd>
            <dt>TLS 인증서 검증</dt><dd>{c.verify_tls ? "켬" : <Status kind="warning">끔</Status>}</dd>
            <dt>적용</dt><dd>{applied}</dd>
            {c.updated_ms && <><dt>마지막 변경</dt><dd>{c.updated_by} · {fmtTime(c.updated_ms)}</dd></>}
          </dl>
        ) : (
          <form onSubmit={(e) => { e.preventDefault(); save.mutate(); }} style={{ display: "grid", gap: 12 }}>
            <div className="form-grid">
              <label>주소
                <input value={form.url} onChange={(e) => edit({ url: e.target.value })} placeholder="https://tb.example.com" required />
              </label>
              <label>계정 (읽기 전용 권장)
                <input value={form.username} onChange={(e) => edit({ username: e.target.value })} autoComplete="off" required />
              </label>
              <label>비밀번호
                <input type="password" value={form.password} onChange={(e) => edit({ password: e.target.value })}
                  autoComplete="new-password" required={needPassword}
                  placeholder={needPassword ? "비밀번호 입력" : "변경하지 않으려면 비워 두세요"} />
              </label>
              <label className="check">
                <input type="checkbox" checked={form.verify_tls} onChange={(e) => edit({ verify_tls: e.target.checked })} />
                TLS 인증서 검증
              </label>
            </div>
            {!form.verify_tls && <div className="sub">인증서 검증을 끄면 중간자 공격에 취약합니다. 사내 인증서라면 서버에 <code>TB_CA_BUNDLE</code>을 지정하는 편이 안전합니다.</div>}
            {urlChanged && (
              <div className="banner warning" style={{ marginBottom: 0 }}>
                이미 수집한 데이터가 있습니다. 다른 ThingsBoard로 바꾸면 기존 데이터와 새 데이터가 한 DB에 섞입니다.
                새 ThingsBoard라면 새 DB(<code>THINGLENS_DB</code>)로 따로 실행하는 것을 권장합니다.
              </div>
            )}
            {tested && (
              <div className={`banner ${tested.ok ? "" : "critical"}`} role="status"
                style={{ marginBottom: 0, ...(tested.ok ? { borderColor: "var(--status-good)" } : {}) }}>
                {tested.ok ? <Status kind="good">{tested.message}</Status> : tested.message}
              </div>
            )}
            {test.error && <ErrorBox error={test.error} />}
            {save.error && <ErrorBox error={save.error} />}
            <div className="actions">
              <button type="button" onClick={() => test.mutate()} disabled={test.isPending || !form.url || !form.username}
                title="입력한 값으로 TB에 한 번 로그인해 봅니다 (저장하지 않음, 재시도 없음)">
                {test.isPending ? "시험 중…" : "연결 시험"}
              </button>
              <button className="primary" disabled={save.isPending}>저장</button>
              <button type="button" onClick={() => setForm(null)}>취소</button>
            </div>
            <div className="sub">저장하면 수집 워커가 재시작 없이 몇 초 안에 새 설정으로 접속합니다. 잘못된 비밀번호로 로그인이 거부되면 TB 계정 잠김을 막으려고
              30분간 요청을 멈추므로, 먼저 '연결 시험'으로 확인하세요.</div>
          </form>
        )}
      </div>
    </>
  );
}
