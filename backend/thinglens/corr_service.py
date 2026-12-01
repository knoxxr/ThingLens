"""상관 분석 서비스 (Phase 5): 저장된 메타데이터 + 시계열 캐시 → correlation 엔진.

  run_analysis      : 사용자가 고른 엔티티·키·기간의 상관 행렬, 유의성(FDR), 지연, 형제 이탈
  pair_detail       : 두 시리즈의 겹쳐 보기(표준화)·지연 상관 곡선
  corr_check        : [C] 매일 — 같은 상위·같은 의미 묶음의 기준선 대비 상관 깨짐, [F] 중복 센서
  gaps              : [F] 형제는 측정하는데 빠진 의미
  correlated_with   : [A] 360° '상관 높은 엔티티 Top 10'

모두 로컬 캐시만 읽는다 — TB 요청 없음.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

from . import correlation as C
from .db import Tx, now_ms
from .semantics.dictionary import SEMANTICS
from .tsstore import DAY_MS, HOUR_MS, MIN_MS, TsStore

RESOLUTIONS = {"1s": 1_000, "10s": 10_000, "1m": MIN_MS, "10m": 10 * MIN_MS, "1h": HOUR_MS}
MAX_SERIES = 150
MAX_POINTS = 200_000


def tz_offset_ms(tz: str) -> int:
    return int(datetime.now(ZoneInfo(tz)).utcoffset().total_seconds() * 1000)


def series_catalog(conn, entity_ids: set[str] | None) -> list[dict]:
    """상관 분석 대상이 될 수 있는 숫자형 텔레메트리 시리즈."""
    rows = conn.execute(
        "SELECT e.id entity_id, e.name, e.profile, e.entity_type, k.key, a.data_type, a.semantic, a.status, a.unit,"
        " p.tier, p.interval_s, p.irregular, w.last_ms"
        " FROM ts_key k JOIN entity e ON e.id=k.entity_id"
        " LEFT JOIN key_analysis a ON a.entity_id=k.entity_id AND a.source='TS' AND a.key=k.key"
        " LEFT JOIN key_profile p ON p.entity_id=k.entity_id AND p.key=k.key"
        " LEFT JOIN ts_watermark w ON w.entity_id=k.entity_id AND w.key=k.key"
        " WHERE e.deleted_ms IS NULL AND a.data_type IN ('continuous','counter','binary') AND w.last_ms IS NOT NULL"
    ).fetchall()
    parents: dict[str, str] = {}
    for r in conn.execute("SELECT from_id, to_id FROM relation WHERE rel_type='Contains' ORDER BY from_id"):
        parents.setdefault(r["to_id"], r["from_id"])
    out = []
    for r in rows:
        if entity_ids is not None and r["entity_id"] not in entity_ids:
            continue
        sem = r["semantic"] if r["status"] in ("AUTO", "CONFIRMED") else "unknown"
        out.append({**dict(r), "id": f'{r["entity_id"]}:{r["key"]}', "semantic": sem,
                    "parent_id": parents.get(r["entity_id"]), "label": f'{r["name"]} · {r["key"]}'})
    return out


def _load(store: TsStore, cat: list[dict], start: int, end: int, bucket: int) -> list[C.Series]:
    out = []
    for c in cat:
        ts, v = store.read(c["entity_id"], c["key"], start, end, bucket)
        out.append(C.Series(c["id"], c["label"], ts, v, kind=c["data_type"] or "continuous",
                            irregular=bool(c["irregular"]) or c["tier"] == "low", meta=c))
    return out


# --------------------------------------------------------------------------- #
# 사용자 분석
# --------------------------------------------------------------------------- #
def run_analysis(conn, store: TsStore, cat: list[dict], *, hours: float, resolution: str, method: str = "pearson",
                 difference: bool = False, remove_daily: bool = False, tz: str = "Asia/Seoul",
                 end_ms: int | None = None, max_lag: int = 30, top_pairs: int = 50) -> dict:
    if resolution not in RESOLUTIONS:
        raise ValueError(f"해상도는 {', '.join(RESOLUTIONS)} 중 하나")
    bucket = RESOLUTIONS[resolution]
    end = (end_ms or now_ms()) // bucket * bucket
    start = end - int(hours * HOUR_MS)
    if bucket < MIN_MS and hours > 6:
        raise ValueError("초 단위 해상도(고해상도 모드)는 최근 6시간 이내만 가능합니다 (원시값 보존 기간)")
    if (end - start) // bucket > MAX_POINTS:
        raise ValueError(f"시점이 너무 많습니다 ({(end - start) // bucket:,}개). 기간을 줄이거나 해상도를 낮추세요")
    if len(cat) > MAX_SERIES:
        raise ValueError(f"시리즈가 너무 많습니다 ({len(cat)}개, 최대 {MAX_SERIES})")
    series = _load(store, cat, start, end, bucket)
    grid, mat, kept, excluded = C.align(series, start, end, bucket)
    mat = C.transform(mat, grid, difference=difference, remove_daily=remove_daily, tz_offset_ms=tz_offset_ms(tz))
    r, n, neff = C.pairwise(mat, method)
    pm = C.significance(mat)  # 차분 기반 유의성
    k = len(kept)
    pairs = []
    for i in range(k):
        for j in range(i + 1, k):
            if not math.isnan(r[i, j]):
                pairs.append((i, j, float(r[i, j]), float(pm[i, j])))
    q = C.fdr_bh([p[3] for p in pairs])
    ranked = sorted(zip(pairs, q), key=lambda x: -abs(x[0][2]))
    top = []
    for (i, j, rr, p), qq in ranked[:top_pairs]:
        lag, rl, _ = C.lagged(mat[i], mat[j], min(max_lag, max(1, mat.shape[1] // 4)))
        top.append({"a": kept[i].id, "b": kept[j].id, "a_label": kept[i].label, "b_label": kept[j].label,
                    "r": round(rr, 4), "p": float(p), "q": float(qq), "n": int(n[i, j]), "n_eff": round(float(neff[i, j]), 1),
                    "significant": bool(qq < 0.05), "lag_buckets": lag, "lag_seconds": lag * bucket / 1000,
                    "r_at_lag": None if math.isnan(rl) else round(rl, 4),
                    "same_parent": kept[i].meta["parent_id"] == kept[j].meta["parent_id"] and kept[i].meta["parent_id"] is not None})
    groups: dict[str, list[int]] = defaultdict(list)
    for idx, s in enumerate(kept):
        if s.meta["parent_id"] and s.meta["semantic"] != "unknown":
            groups[f'{s.meta["parent_id"]}|{s.meta["semantic"]}'].append(idx)
    dev = []
    for d in C.sibling_deviation(mat, groups):
        s = kept[d["index"]]
        dev.append({**d, "id": s.id, "label": s.label, "semantic": s.meta["semantic"],
                    "message": f'{s.label} 이(가) 같은 묶음의 다른 {SEMANTICS.get(s.meta["semantic"], {}).get("ko", "")} 센서들과 따로 움직입니다 (r={d["r_with_group"]}, 묶음 중앙값 {d["group_median_r"]})'})
    order = C.leaf_order(r)
    return {
        "window": {"start": start, "end": end, "bucket_ms": bucket, "points": len(grid)},
        "options": {"method": method, "difference": difference, "remove_daily": remove_daily, "resolution": resolution},
        "series": [{"id": s.id, "label": s.label, "entity_id": s.meta["entity_id"], "key": s.meta["key"],
                    "semantic": s.meta["semantic"], "unit": s.meta.get("unit"), "kind": s.kind} for s in kept],
        "order": order,
        "matrix": [[None if math.isnan(x) else round(float(x), 4) for x in row] for row in r],
        "excluded": excluded,
        "top_pairs": top,
        "significant_pairs": int(sum(1 for x in q if x < 0.05)),
        "total_pairs": len(pairs),
        "sibling_deviation": dev,
    }


def pair_detail(store: TsStore, a: dict, b: dict, *, hours: float, resolution: str, difference: bool = False,
                remove_daily: bool = False, tz: str = "Asia/Seoul", max_lag: int = 60) -> dict:
    bucket = RESOLUTIONS[resolution]
    end = now_ms() // bucket * bucket
    start = end - int(hours * HOUR_MS)
    grid, mat, kept, excluded = C.align(_load(store, [a, b], start, end, bucket), start, end, bucket)
    if len(kept) < 2:
        return {"error": "두 시리즈 중 하나 이상에 분석할 데이터가 부족합니다", "excluded": excluded}
    mat = C.transform(mat, grid, difference=difference, remove_daily=remove_daily, tz_offset_ms=tz_offset_ms(tz))
    lag, rl, curve = C.lagged(mat[0], mat[1], min(max_lag, max(1, mat.shape[1] // 4)))
    z = (mat - np.nanmean(mat, axis=1, keepdims=True)) / np.nanstd(mat, axis=1, keepdims=True)
    step = max(1, len(grid) // 1500)  # 화면용 축소
    return {
        "labels": [k.label for k in kept], "bucket_ms": bucket,
        "ts": grid[::step].tolist(),
        "z": [[None if math.isnan(x) else round(float(x), 3) for x in row[::step]] for row in z],
        "lag_buckets": lag, "lag_seconds": lag * bucket / 1000, "r_at_lag": None if math.isnan(rl) else round(rl, 4),
        "lag_curve": [{"lag": L - (len(curve) // 2), "r": None if math.isnan(x) else round(float(x), 4)}
                      for L, x in enumerate(curve)],
    }


# --------------------------------------------------------------------------- #
# [C] 상관 변화 감지 + [F] 중복 센서 (매일, 로컬)
# --------------------------------------------------------------------------- #
# 장치 자체 상태(배터리·통신 품질·위치 등)는 공간·공정을 재는 값이 아니어서 상관 변화·중복 판단에서 뺀다
DEVICE_HEALTH = {"battery", "signal", "snr", "latitude", "longitude", "runtime"}


def corr_check(conn, store: TsStore, settings) -> dict:
    """[C] 상관 변화 점검과 [F] 중복 판단 기준값 갱신.
    평소 상관 = 기준 기간의 하루별 상관의 중앙값 — 기준 기간 끝에 이미 깨진 하루가 섞여도 '평소'가 흔들리지 않게.
    최근 구간에서 값이 고정된 시리즈는 상관을 따지지 않는다 (품질 점검 FLATLINE 이 다룬다)."""
    cat = [c for c in series_catalog(conn, None) if c["data_type"] == "continuous" and c["parent_id"]
           and c["semantic"] != "unknown" and c["semantic"] not in DEVICE_HEALTH]
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for c in cat:
        groups[(c["parent_id"], c["semantic"])].append(c)
    bucket = 10 * MIN_MS
    end = now_ms() // bucket * bucket
    cur_start = end - int(settings.corr_current_hours * HOUR_MS)
    base_start = end - int(settings.corr_baseline_days * DAY_MS)
    tz = tz_offset_ms(settings.timezone)
    t = now_ms()
    seen_events = set()
    broken_pairs = 0
    with Tx(conn):
        for (parent, sem), members in groups.items():
            if len(members) < 2:
                continue
            series = _load(store, members, base_start, end, bucket)
            grid, mat, kept, _ = C.align(series, base_start, end, bucket, max_missing=0.6)
            if len(kept) < 2:
                continue
            raw = mat
            base = grid < cur_start
            # 하루 주기로 인한 상관 제외 — 하루 패턴은 기준 기간에서만 구한다
            mat = C.transform(mat, grid, remove_daily=True, tz_offset_ms=tz, profile_mask=base)
            days = [(d, d + DAY_MS) for d in range(cur_start - DAY_MS, base_start - 1, -DAY_MS)]
            day_sel = [(grid >= a) & (grid < b) for a, b in days]
            flat_now = [_flat(raw[i, ~base]) for i in range(len(kept))]
            # 중복 판단은 1분 값으로 — 10분 평균은 센서 잡음을 가려 같은 공간의 센서가 모두 '같은 값'처럼 보인다
            minute = {s.id: store.read(s.meta["entity_id"], s.meta["key"], base_start, cur_start, MIN_MS) for s in kept}
            broken: dict[int, list] = defaultdict(list)
            n_pairs = 0
            for i in range(len(kept)):
                for j in range(i + 1, len(kept)):
                    rb, nb = _daily_median_r(mat[i], mat[j], raw[i], raw[j], day_sel)
                    if rb is None:
                        rb, nb = _r(mat[i, base], mat[j, base])
                    rn, nn = (None, 0) if flat_now[i] or flat_now[j] else _r(mat[i, ~base], mat[j, ~base])
                    resid = C.residual_ratio(*_raw_pair(minute[kept[i].id], minute[kept[j].id], base_start, cur_start))
                    pid = "|".join(sorted([kept[i].id, kept[j].id]))
                    conn.execute(
                        "INSERT INTO corr_baseline (pair_id, entity_a, key_a, entity_b, key_b, parent_id, semantic, r_base,"
                        " r_now, n_base, n_now, residual, computed_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(pair_id) DO UPDATE SET r_base=excluded.r_base, r_now=excluded.r_now,"
                        " n_base=excluded.n_base, n_now=excluded.n_now, residual=excluded.residual,"
                        " computed_ms=excluded.computed_ms",
                        (pid, kept[i].meta["entity_id"], kept[i].meta["key"], kept[j].meta["entity_id"],
                         kept[j].meta["key"], parent, sem, _nz(rb), _nz(rn), nb, nn, _nz(resid), t))
                    if rb is None or rb < settings.corr_baseline_min:
                        continue
                    n_pairs += 1
                    if rn is not None and rn < rb - settings.corr_drop:
                        broken[i].append((j, rb, rn))
                        broken[j].append((i, rb, rn))
                        broken_pairs += 1
            if not n_pairs:
                continue
            # 한 센서가 자기 쌍 대부분에서 깨졌으면 SINGLE, 묶음 전체가 깨졌으면 GROUP
            total_broken = sum(len(v) for v in broken.values()) // 2
            singles = [i for i, v in broken.items()
                       if len(v) >= max(1, 0.6 * sum(1 for j in range(len(kept)) if j != i))]
            if len(kept) >= 3 and singles and len(singles) <= len(kept) // 2:
                for i in singles:
                    rb = float(np.mean([x[1] for x in broken[i]]))
                    rn = float(np.mean([x[2] for x in broken[i]]))
                    msg = (f'{kept[i].label} 이(가) 같은 묶음의 다른 {SEMANTICS.get(sem, {}).get("ko", sem)} 센서들과 '
                           f'최근 {settings.corr_current_hours:g}시간 따로 움직입니다 (평소 r={rb:.2f} → 최근 {rn:.2f})')
                    seen_events.add(_upsert_event(conn, kept[i].meta["entity_id"], kept[i].meta["key"], parent, sem,
                                                  "SINGLE", rb, rn, len(broken[i]), msg, t))
            elif total_broken and total_broken >= 0.6 * n_pairs:
                rb = float(np.mean([x[1] for v in broken.values() for x in v]))
                rn = float(np.mean([x[2] for v in broken.values() for x in v]))
                pname = conn.execute("SELECT name FROM entity WHERE id=?", (parent,)).fetchone()
                msg = (f'{pname[0] if pname else parent} 아래 {SEMANTICS.get(sem, {}).get("ko", sem)} 센서들의 상관이 '
                       f'함께 바뀌었습니다 (평소 r={rb:.2f} → 최근 {rn:.2f}) — 공정·환경 변화 가능성')
                seen_events.add(_upsert_event(conn, parent, None, parent, sem, "GROUP", rb, rn, total_broken, msg, t))
        for r in conn.execute("SELECT id FROM corr_event WHERE resolved_ms IS NULL").fetchall():
            if r["id"] not in seen_events:
                conn.execute("UPDATE corr_event SET resolved_ms=? WHERE id=?", (t, r["id"]))
    return {"groups": len(groups), "broken_pairs": broken_pairs, "open_events": len(seen_events)}


def _flat(v: np.ndarray) -> bool:
    ok = v[~np.isnan(v)]
    return ok.size > 0 and float(ok.std()) < 1e-9


def _daily_median_r(a, b, raw_a, raw_b, day_sel) -> tuple[float | None, int]:
    """하루별 상관의 중앙값. 값이 고정된 날은 뺀다. 쓸 수 있는 날이 3일 미만이면 None (전체 구간 상관으로 대신)."""
    rs, n = [], 0
    for sel in day_sel:
        if _flat(raw_a[sel]) or _flat(raw_b[sel]):
            continue
        r, k = _r(a[sel], b[sel])
        if r is not None and k >= 36:     # 하루의 1/4 이상 (10분 버킷 기준)
            rs.append(r)
            n += k
    return (float(np.median(rs)), n) if len(rs) >= 3 else (None, n)


def _r(a: np.ndarray, b: np.ndarray) -> tuple[float | None, int]:
    ok = ~np.isnan(a) & ~np.isnan(b)
    n = int(ok.sum())
    if n < 6 or a[ok].std() == 0 or b[ok].std() == 0:
        return None, n
    return float(np.corrcoef(a[ok], b[ok])[0, 1]), n


def _raw_pair(a: tuple, b: tuple, start: int, end: int):
    """1분 격자에 맞춘 두 시리즈 원래 값 (하루 주기 제거 전 — 같은 값을 내는지 보려는 것)."""
    grid = np.arange(start // MIN_MS * MIN_MS, end, MIN_MS, dtype=np.int64)
    out = []
    for ts, vals in (a, b):
        v = np.full(len(grid), np.nan)
        if len(ts):
            idx = ((ts - grid[0]) // MIN_MS).astype(np.int64)
            ok = (idx >= 0) & (idx < len(grid))
            v[idx[ok]] = vals[ok]
        out.append(v)
    return out


def _nz(x):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else x


def _upsert_event(conn, entity_id, key, parent, sem, pattern, rb, rn, pairs, msg, t) -> int:
    row = conn.execute("SELECT id FROM corr_event WHERE entity_id=? AND key IS ? AND pattern=? AND semantic=?"
                       " AND resolved_ms IS NULL", (entity_id, key, pattern, sem)).fetchone()
    if row:
        conn.execute("UPDATE corr_event SET r_base=?, r_now=?, pairs=?, message=?, last_detected_ms=? WHERE id=?",
                     (rb, rn, pairs, msg, t, row["id"]))
        return row["id"]
    cur = conn.execute("INSERT INTO corr_event (entity_id, key, parent_id, semantic, pattern, r_base, r_now, pairs,"
                       " message, first_detected_ms, last_detected_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (entity_id, key, parent, sem, pattern, rb, rn, pairs, msg, t, t))
    return cur.lastrowid


def redundant_pairs(conn, entity_ids: set[str] | None, *, r_min: float = 0.98, residual_max: float = 0.05) -> list[dict]:
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM entity")}
    out = []
    for r in conn.execute("SELECT * FROM corr_baseline WHERE residual IS NOT NULL AND residual <= ?", (residual_max,)):
        if entity_ids is not None and not (r["entity_a"] in entity_ids and r["entity_b"] in entity_ids):
            continue
        if r["r_base"] is None:
            continue
        out.append({"a": names.get(r["entity_a"]), "a_id": r["entity_a"], "key_a": r["key_a"],
                    "b": names.get(r["entity_b"]), "b_id": r["entity_b"], "key_b": r["key_b"],
                    "semantic": r["semantic"], "residual": round(r["residual"], 4), "r_base": round(r["r_base"], 3),
                    "parent": names.get(r["parent_id"]),
                    "message": f'{names.get(r["entity_a"])}·{names.get(r["entity_b"])} 의 '
                               f'{SEMANTICS.get(r["semantic"], {}).get("ko", r["semantic"])} 값이 사실상 같습니다 '
                               f'(차이 {r["residual"]:.1%}) — 중복 센서이거나 같은 신호를 복제 중일 수 있습니다'})
    _ = r_min  # 잔차 기준이 더 엄격하므로 r 은 참고용으로만 저장
    return out


def gaps(conn, entity_ids: set[str] | None) -> list[dict]:
    """[F] 측정 공백: 같은 상위 아래 같은 프로파일 형제의 60% 이상이 측정하는 의미가 빠진 디바이스,
    같은 프로파일 형제 에셋 60% 이상의 하위에 있는 의미가 하위 전체에 없는 에셋."""
    ents = {r["id"]: dict(r) for r in conn.execute("SELECT id, name, entity_type, profile FROM entity WHERE deleted_ms IS NULL")}
    parents: dict[str, list[str]] = defaultdict(list)
    children: dict[str, list[str]] = defaultdict(list)
    for r in conn.execute("SELECT from_id, to_id FROM relation WHERE rel_type='Contains'"):
        if r["from_id"] in ents and r["to_id"] in ents:
            parents[r["to_id"]].append(r["from_id"])
            children[r["from_id"]].append(r["to_id"])
    sems: dict[str, set[str]] = defaultdict(set)
    for r in conn.execute("SELECT entity_id, semantic FROM key_analysis WHERE source='TS' AND status IN ('AUTO','CONFIRMED')"
                          " AND semantic != 'unknown'"):
        sems[r["entity_id"]].add(r["semantic"])

    def subtree_sems(a, seen=None):
        seen = seen or set()
        out = set(sems.get(a, set()))
        for c in children.get(a, []):
            if c not in seen:
                seen.add(c)
                out |= subtree_sems(c, seen)
        return out

    out = []
    for parent, kids in children.items():
        by_prof: dict[tuple, list[str]] = defaultdict(list)
        for k in kids:
            by_prof[(ents[k]["entity_type"], ents[k]["profile"])].append(k)
        for (etype, prof), group in by_prof.items():
            if len(group) < 3:
                continue
            have = {k: (sems.get(k, set()) if etype == "DEVICE" else subtree_sems(k)) for k in group}
            cnt = Counter(s for v in have.values() for s in v)
            for k in group:
                if entity_ids is not None and k not in entity_ids:
                    continue
                for s, n in cnt.items():
                    if n >= 0.6 * len(group) and s not in have[k]:
                        out.append({"entity_id": k, "entity": ents[k]["name"], "entity_type": etype, "profile": prof,
                                    "parent": ents[parent]["name"], "semantic": s,
                                    "message": f'{ents[k]["name"]} {"하위" if etype == "ASSET" else ""}에는 '
                                               f'{SEMANTICS.get(s, {}).get("ko", s)} 측정이 없습니다 '
                                               f'(같은 {prof} {n}/{len(group)}개는 측정)'})
    return out


def correlated_with(conn, store: TsStore, entity_id: str, entity_ids: set[str] | None, tz: str, top: int = 10) -> list[dict]:
    """[A] 360°: 이 엔티티의 시리즈와 상관이 높은 주변(같은 상위의 하위 전체) 시리즈 — 최근 7일, 10분, 하루 주기 제거."""
    parent = conn.execute("SELECT from_id FROM relation WHERE to_id=? AND rel_type='Contains' ORDER BY from_id",
                          (entity_id,)).fetchone()
    scope_root = parent[0] if parent else entity_id
    nearby, stack = {scope_root}, [scope_root]
    while stack:
        x = stack.pop()
        for r in conn.execute("SELECT to_id FROM relation WHERE from_id=? AND rel_type='Contains'", (x,)):
            if r[0] not in nearby:
                nearby.add(r[0])
                stack.append(r[0])
    if entity_ids is not None:
        nearby &= entity_ids
    cat = [c for c in series_catalog(conn, nearby) if c["data_type"] in ("continuous", "counter")
           and c["semantic"] not in DEVICE_HEALTH][:60]
    mine = [i for i, c in enumerate(cat) if c["entity_id"] == entity_id]
    if not mine or len(cat) < 2:
        return []
    bucket = 10 * MIN_MS
    end = now_ms() // bucket * bucket
    start = end - 7 * DAY_MS
    loaded = _load(store, cat, start, end, bucket)
    # 설치 직후처럼 7일치가 아직 없으면 실제로 쌓인 구간만 사용 (결측률로 전부 제외되지 않게)
    firsts = [int(s.ts[0]) for s in loaded if len(s.ts)]
    if firsts:
        start = max(start, int(np.median(firsts)))
    if end - start < 6 * HOUR_MS:
        return []
    grid, mat, kept, _ = C.align(loaded, start, end, bucket, max_missing=0.5)
    mat = C.transform(mat, grid, remove_daily=True, tz_offset_ms=tz_offset_ms(tz))
    idx_mine = [i for i, s in enumerate(kept) if s.meta["entity_id"] == entity_id]
    out = []
    for i in idx_mine:
        for j, s in enumerate(kept):
            if s.meta["entity_id"] == entity_id:
                continue
            r, n = _r(mat[i], mat[j])
            if r is None:
                continue
            out.append({"mine": kept[i].meta["key"], "entity_id": s.meta["entity_id"], "entity": s.meta["name"],
                        "key": s.meta["key"], "semantic": s.meta["semantic"], "r": round(r, 3), "n": n})
    out.sort(key=lambda x: -abs(x["r"]))
    best: dict[tuple, dict] = {}
    for o in out:  # 상대 시리즈별 최고 1개
        best.setdefault((o["entity_id"], o["key"]), o)
    return list(best.values())[:top]
