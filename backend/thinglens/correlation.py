"""상관 분석 엔진 (계획서 §5.3, Phase 5). numpy 만 사용하는 순수 함수.

전처리
  - 공통 시간 격자 정렬, 짧은 빈칸은 선형 보간(규칙 키) / 직전 값 유지(이벤트형 키)
  - 결측률이 기준(기본 30%)을 넘는 시리즈는 이유와 함께 제외
  - 누적 카운터는 차분(증가량)으로 바꿔 비교
  - 선택: 차분(추세 제거), 일주기(시각별 평균) 제거 — 공통 추세·하루 주기로 인한 '가짜 상관' 완화
통계
  - 피어슨 / 스피어먼, 쌍별 유효 구간만 사용
  - 시계열 자기상관을 반영한 유효 표본 수(n_eff)로 p-value 계산 후 Benjamini–Hochberg FDR 보정
  - 지연 상관: 표준화 후 FFT 교차상관으로 ±L 버킷 범위 최대 |r|
  - 형제 이탈: 같은 묶음의 다른 시리즈 중앙값과의 상관이 낮은 시리즈
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np


@dataclass
class Series:
    id: str                 # 'entity_id:key'
    label: str              # 화면 표시용
    ts: np.ndarray          # 버킷 시각 (int64)
    values: np.ndarray      # 버킷 평균
    kind: str = "continuous"  # continuous | counter | binary | categorical
    irregular: bool = False   # 이벤트형(변화 시 보고) → 직전 값 유지
    meta: dict = field(default_factory=dict)


def align(series: list[Series], start: int, end: int, bucket_ms: int, *, max_missing: float = 0.3,
          gap_fill: int = 5) -> tuple[np.ndarray, np.ndarray, list[Series], list[dict]]:
    """→ (격자 시각, 행렬[시리즈×시간], 포함 시리즈, 제외 목록)"""
    grid = np.arange(start // bucket_ms * bucket_ms, end, bucket_ms, dtype=np.int64)
    n = len(grid)
    rows, kept, excluded = [], [], []
    for s in series:
        v = np.full(n, np.nan)
        if len(s.ts):
            idx = ((s.ts - grid[0]) // bucket_ms).astype(np.int64)
            ok = (idx >= 0) & (idx < n)
            v[idx[ok]] = s.values[ok]
        if s.irregular or s.kind in ("binary", "categorical"):
            v = _ffill(v, limit=None)
        else:
            v = _interp_short(v, gap_fill)
        if s.kind == "counter":
            d = np.diff(v, prepend=np.nan)
            d[d < 0] = np.nan  # 리셋 구간 제외
            v = d
        missing = float(np.isnan(v).mean()) if n else 1.0
        if missing > max_missing:
            excluded.append({"id": s.id, "label": s.label, "reason": f"결측률 {missing:.0%} (기준 {max_missing:.0%} 초과)"})
            continue
        if np.nanstd(v) == 0 or np.isnan(np.nanstd(v)):
            excluded.append({"id": s.id, "label": s.label, "reason": "값 변화 없음 (상관 계산 불가)"})
            continue
        rows.append(v)
        kept.append(s)
    mat = np.vstack(rows) if rows else np.empty((0, n))
    return grid, mat, kept, excluded


def _ffill(v: np.ndarray, limit: int | None) -> np.ndarray:
    out = v.copy()
    last, run = np.nan, 0
    for i in range(len(out)):
        if np.isnan(out[i]):
            run += 1
            if not np.isnan(last) and (limit is None or run <= limit):
                out[i] = last
        else:
            last, run = out[i], 0
    return out


def _interp_short(v: np.ndarray, max_gap: int) -> np.ndarray:
    out = v.copy()
    isn = np.isnan(out)
    if not isn.any() or isn.all():
        return out
    i, n = 0, len(out)
    while i < n:
        if isn[i]:
            j = i
            while j < n and isn[j]:
                j += 1
            if 0 < i and j < n and j - i <= max_gap:
                out[i:j] = np.interp(np.arange(i, j), [i - 1, j], [out[i - 1], out[j]])
            i = j
        else:
            i += 1
    return out


def transform(mat: np.ndarray, grid: np.ndarray, *, difference: bool = False, remove_daily: bool = False,
              tz_offset_ms: int = 9 * 3_600_000, profile_mask: np.ndarray | None = None) -> np.ndarray:
    """remove_daily: 시간대(시)별 평균을 뺀다. profile_mask 를 주면 그 열(예: 기준 기간)로만 평균을 구해
    전체에 적용 — 최근 구간의 이상한 움직임이 '평소 하루 패턴'에 섞이지 않게."""
    m = mat.copy()
    if remove_daily and m.size:
        hour = ((grid + tz_offset_ms) // 3_600_000) % 24
        for h in range(24):
            sel = hour == h
            ref = sel & profile_mask if profile_mask is not None else sel
            if not ref.any():
                ref = sel
            if sel.any():
                with np.errstate(all="ignore"):
                    mean = np.nanmean(mat[:, ref], axis=1, keepdims=True)
                m[:, sel] -= np.nan_to_num(mean)
    if difference and m.size:
        m = np.diff(m, axis=1, prepend=np.nan)
    return m


def _rank(v: np.ndarray) -> np.ndarray:
    out = np.full(len(v), np.nan)
    ok = ~np.isnan(v)
    order = v[ok].argsort(kind="mergesort")
    r = np.empty(order.size)
    r[order] = np.arange(order.size, dtype=float)
    out[ok] = r
    return out


def _lag1(v: np.ndarray) -> float:
    a, b = v[:-1], v[1:]
    ok = ~np.isnan(a) & ~np.isnan(b)
    if ok.sum() < 3:
        return 0.0
    a, b = a[ok], b[ok]
    if a.std() == 0 or b.std() == 0:
        return 0.0
    return float(np.corrcoef(a, b)[0, 1])


def pairwise(mat: np.ndarray, method: str = "pearson") -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """→ (r 행렬, 유효 표본 수 n 행렬, 자기상관 보정 n_eff 행렬)"""
    k = mat.shape[0]
    m = np.vstack([_rank(row) for row in mat]) if method == "spearman" and k else mat
    r = np.eye(k)
    n = np.zeros((k, k), dtype=int)
    neff = np.zeros((k, k))
    ac = [_lag1(row) for row in m]
    valid = ~np.isnan(m)
    for i in range(k):
        n[i, i] = int(valid[i].sum())
        for j in range(i + 1, k):
            ok = valid[i] & valid[j]
            c = int(ok.sum())
            n[i, j] = n[j, i] = c
            if c < 3:
                r[i, j] = r[j, i] = np.nan
                continue
            a, b = m[i, ok], m[j, ok]
            sa, sb = a.std(), b.std()
            rr = float(((a - a.mean()) * (b - b.mean())).mean() / (sa * sb)) if sa > 0 and sb > 0 else np.nan
            r[i, j] = r[j, i] = rr
            rho = ac[i] * ac[j]
            ne = c * (1 - rho) / (1 + rho) if rho < 1 else 3.0  # Bartlett 근사
            neff[i, j] = neff[j, i] = float(min(c, max(3.0, ne)))
    return r, n, neff


def significance(mat: np.ndarray) -> np.ndarray:
    """유의성은 1차 차분(사전 백색화)한 시리즈로 계산한 p-value 행렬.
    부드럽게 움직이는 시계열은 자기상관이 1에 가까워 수준값 그대로는 유효 표본이 거의 0이 되고(근사 붕괴),
    공통 추세만으로도 가짜 상관이 생긴다. 차분하면 둘 다 크게 줄어든다."""
    d = np.diff(mat, axis=1) if mat.shape[1] > 1 else mat
    r, _, neff = pairwise(d)
    k = mat.shape[0]
    p = np.ones((k, k))
    for i in range(k):
        for j in range(i + 1, k):
            p[i, j] = p[j, i] = p_value(r[i, j], neff[i, j])
    return p


def p_value(r: float, n_eff: float) -> float:
    if r is None or math.isnan(r) or n_eff <= 3:
        return 1.0
    rr = max(-0.999999, min(0.999999, r))
    z = math.atanh(rr) * math.sqrt(n_eff - 3)
    return math.erfc(abs(z) / math.sqrt(2))


def fdr_bh(pvals: list[float]) -> list[float]:
    m = len(pvals)
    if not m:
        return []
    order = sorted(range(m), key=lambda i: pvals[i])
    q = [0.0] * m
    prev = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        prev = min(prev, pvals[i] * m / rank)
        q[i] = prev
    return q


def lagged(a: np.ndarray, b: np.ndarray, max_lag: int, prewhiten: bool = True) -> tuple[int, float, np.ndarray]:
    """b 가 a 를 몇 버킷 늦게 따라가는지. 양수 lag = b 가 늦음. → (최적 lag, 그 lag 에서 수준값 r, 곡선[-L..L])
    prewhiten=True: 1차 차분으로 최적 lag 를 찾는다(부드러운 신호는 수준값 교차상관이 평평해 1~2 버킷씩 틀리기 쉬움).
    곡선도 차분 기준이고, 돌려주는 r 은 그 lag 만큼 민 수준값의 상관이다."""
    if prewhiten:
        da, db = np.diff(a, prepend=np.nan), np.diff(b, prepend=np.nan)
        lag, _, curve = lagged(da, db, max_lag, prewhiten=False)
        return lag, _shift_r(a, b, lag), curve
    ok = ~np.isnan(a) & ~np.isnan(b)
    if ok.sum() < 10:
        return 0, float("nan"), np.full(2 * max_lag + 1, np.nan)
    x = np.where(ok, a - np.nanmean(a[ok]), 0.0)
    y = np.where(ok, b - np.nanmean(b[ok]), 0.0)
    sx, sy = math.sqrt((x ** 2).sum()), math.sqrt((y ** 2).sum())
    if sx == 0 or sy == 0:
        return 0, float("nan"), np.full(2 * max_lag + 1, np.nan)
    n = len(x)
    size = 1 << (2 * n - 1).bit_length()
    cc = np.fft.irfft(np.fft.rfft(y, size) * np.conj(np.fft.rfft(x, size)), size)
    curve = np.array([cc[lag % size] for lag in range(-max_lag, max_lag + 1)]) / (sx * sy)
    best = int(np.nanargmax(np.abs(curve)))
    return best - max_lag, float(curve[best]), curve


def _shift_r(a: np.ndarray, b: np.ndarray, lag: int) -> float:
    """b 를 lag 만큼 앞당겨(b[t+lag] 와 a[t]) 맞춘 상관."""
    if lag > 0:
        x, y = a[:-lag], b[lag:]
    elif lag < 0:
        x, y = a[-lag:], b[:lag]
    else:
        x, y = a, b
    ok = ~np.isnan(x) & ~np.isnan(y)
    if ok.sum() < 3 or x[ok].std() == 0 or y[ok].std() == 0:
        return float("nan")
    return float(np.corrcoef(x[ok], y[ok])[0, 1])


def leaf_order(r: np.ndarray) -> list[int]:
    """평균 연결 군집(Lance–Williams 갱신, numpy)으로 히트맵 순서 — 비슷한 것끼리 붙게."""
    k = r.shape[0]
    if k <= 2:
        return list(range(k))
    d = 1 - np.nan_to_num(np.abs(r), nan=0.0)
    np.fill_diagonal(d, np.inf)
    members = {i: [i] for i in range(k)}
    size = np.ones(k)
    alive = np.ones(k, dtype=bool)
    for _ in range(k - 1):
        masked = np.where(alive[:, None] & alive[None, :], d, np.inf)
        a, b = np.unravel_index(np.argmin(masked), masked.shape)
        a, b = int(min(a, b)), int(max(a, b))
        new = (d[a] * size[a] + d[b] * size[b]) / (size[a] + size[b])
        d[a, :] = new
        d[:, a] = new
        d[a, a] = np.inf
        alive[b] = False
        size[a] += size[b]
        members[a] = members[a] + members.pop(b)
    return members[int(np.flatnonzero(alive)[0])]


def sibling_deviation(mat: np.ndarray, groups: dict[str, list[int]], *, low: float = 0.5,
                      typical: float = 0.7) -> list[dict]:
    """각 묶음(같은 상위·같은 의미)에서 다른 구성원 중앙값과의 상관이 낮은 시리즈."""
    out = []
    for gid, idx in groups.items():
        if len(idx) < 3:
            continue
        scores = {}
        for i in idx:
            others = np.nanmedian(mat[[j for j in idx if j != i]], axis=0)
            ok = ~np.isnan(others) & ~np.isnan(mat[i])
            if ok.sum() < 10 or mat[i, ok].std() == 0 or others[ok].std() == 0:
                continue
            scores[i] = float(np.corrcoef(mat[i, ok], others[ok])[0, 1])
        if len(scores) < 3:
            continue
        med = float(np.median(list(scores.values())))
        if med < typical:
            continue
        for i, sc in scores.items():
            if sc < low:
                out.append({"index": i, "group": gid, "r_with_group": round(sc, 3), "group_median_r": round(med, 3)})
    return out


def residual_ratio(a: np.ndarray, b: np.ndarray) -> float:
    """두 시리즈 차이(상수 차이 제거)의 표준편차 / 시리즈 표준편차 — 0에 가까우면 사실상 같은 값."""
    ok = ~np.isnan(a) & ~np.isnan(b)
    if ok.sum() < 10:
        return float("nan")
    d = a[ok] - b[ok]
    s = (a[ok].std() + b[ok].std()) / 2
    return float(d.std() / s) if s > 0 else float("nan")
