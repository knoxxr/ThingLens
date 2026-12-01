"""시계열 증분 수집 (계획서 §3.5–3.7, Phase 5).

- 원시값(agg=NONE, 오래된 것부터)만 요청 — Phase 0 실측 결정
- 키별 워터마크(분 경계)부터 '지금의 분 경계'까지 완결된 분만 받아 1분 집계로 저장 (재시도해도 중복 없음)
- 요청 분할은 planner(보고 주기 등급·요청당 원시값 상한)를 따르고, 응답이 limit 에 닿으면 마지막 분부터 다시 요청
- 작업 1개가 보내는 요청 수를 제한하고(기본 40), 남으면 같은 작업을 다시 큐에 넣어 이어서 수행
- 고빈도 키는 지연 상관 분석용 원시값도 짧게(기본 48시간) 보관
"""

from __future__ import annotations

from ..db import Tx, now_ms
from ..scheduler import queue as q
from ..scheduler.planner import TIER_HIGH, plan_chunks
from ..tsstore import DAY_MS, MIN_MS, TsStore, aggregate_minutes


def _floor_min(t: int) -> int:
    return t // MIN_MS * MIN_MS


def ts_sync(ctx, p: dict) -> None:
    conn, a, s = ctx.conn, ctx.adapter, ctx.settings
    ent = conn.execute("SELECT * FROM entity WHERE id=?", (p["entity_id"],)).fetchone()
    if ent is None or ent["deleted_ms"] is not None:
        return
    store = TsStore(s.ts_root, s.raw_retention_h)
    rows = conn.execute(
        "SELECT k.key, p.interval_s, p.tier, w.last_ms FROM ts_key k"
        " JOIN key_profile p ON p.entity_id=k.entity_id AND p.key=k.key"
        " LEFT JOIN ts_watermark w ON w.entity_id=k.entity_id AND w.key=k.key"
        " WHERE k.entity_id=? AND p.tier IN ('high','mid','low') AND p.interval_s IS NOT NULL", (ent["id"],)).fetchall()
    end = _floor_min(now_ms())
    budget = max(1, s.ts_requests_per_task)
    used = 0
    # (등급, 시작 워터마크)가 같은 키끼리 묶어 요청 (첫 실행 이후엔 보통 모두 같음)
    groups: dict[tuple, list] = {}
    for r in rows:
        days = s.backfill_days_high if r["tier"] == TIER_HIGH else s.backfill_days_other
        start = r["last_ms"] if r["last_ms"] is not None else _floor_min(end - int(days * DAY_MS))
        if start < end:
            groups.setdefault((r["tier"], start), []).append((r["key"], r["interval_s"]))
    remaining = False
    for (tier, start), keys in sorted(groups.items(), key=lambda g: -g[0][1]):  # 최근 것부터(증분 우선)
        # 키 묶음별 커서: 구간 경계가 분 단위가 아니어도 빈틈이 없도록 이어서 사용 (계획은 끝 지점만 참고).
        # 고빈도 키는 키 1개씩 따로 구간이 나오므로 묶음마다 커서를 따로 둔다.
        cursors: dict[tuple, int] = {}
        for ch in plan_chunks(keys, tier, start, end, s.max_points_per_request):
            if used >= budget:
                remaining = True
                break
            cursor = cursors.setdefault(ch.keys, start)
            chunk_end = end if ch.end_ts >= end else max(_floor_min(ch.end_ts), cursor + MIN_MS)
            while cursor < chunk_end and used < budget:
                data = a.ts_raw(ent["entity_type"], ent["id"], list(ch.keys), cursor, chunk_end, ch.limit, order="ASC")
                used += 1
                pts = {k: [(x["ts"], x.get("value")) for x in (data.get(k) or []) if "ts" in x] for k in ch.keys}
                full = [k for k in ch.keys if len(pts[k]) >= ch.limit]
                upto = chunk_end
                if full:  # limit 에 닿음: 마지막으로 받은 분은 미완성일 수 있으니 그 분부터 다시
                    upto = min(_floor_min(pts[k][-1][0]) for k in full)
                    if upto <= cursor:            # 한 분에 limit 이상 — 받은 만큼 저장하고 다음 분으로
                        upto = cursor + MIN_MS
                for k in ch.keys:
                    kp = [x for x in pts[k] if x[0] < upto]
                    if kp:
                        store.write_minutes(ent["id"], k, aggregate_minutes(kp))
                        if tier == TIER_HIGH:
                            store.write_raw(ent["id"], k, kp)
                with Tx(conn):
                    conn.executemany(
                        "INSERT INTO ts_watermark (entity_id, key, last_ms) VALUES (?,?,?)"
                        " ON CONFLICT(entity_id, key) DO UPDATE SET last_ms=excluded.last_ms",
                        [(ent["id"], k, upto) for k in ch.keys])
                cursor = upto
                cursors[ch.keys] = cursor
            if cursor < chunk_end:
                remaining = True
                break
        if remaining:
            break
    if remaining:
        behind = conn.execute("SELECT MIN(last_ms) FROM ts_watermark WHERE entity_id=?", (ent["id"],)).fetchone()[0]
        prio = q.PRIO_BACKFILL if behind is None or end - behind > DAY_MS else q.PRIO_TS_INCREMENTAL
        # 지금 실행 중인 작업과 같은 dedupe 키는 쓸 수 없으므로 이어받기 전용 키 사용
        q.enqueue(conn, "TS_SYNC", {"entity_id": ent["id"]}, prio, f"ts-cont:{ent['id']}:{used}:{end}")
    else:
        conn.execute("UPDATE entity SET ts_synced_ms=? WHERE id=?", (now_ms(), ent["id"]))
