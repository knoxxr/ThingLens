"""시계열 로컬 캐시 (계획서 §3.7, Phase 5).

  data/ts/1m/<entity>/<key>/<YYYYMM>.parquet  : 1분 집계 (ts, avg, min, max, count, last_str) — 보존 13개월
  data/ts/raw/<entity>/<key>/<YYYYMMDD>.parquet: 원시값 (ts, value) — 고빈도 키만, 짧게 보존(기본 48시간)

1시간 집계는 저장하지 않고 1분 집계에서 DuckDB로 즉시 계산한다.
분석은 항상 이 캐시만 읽는다 — TB에 요청하지 않는다.
"""

from __future__ import annotations

import math
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timezone

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

MIN_MS = 60_000
HOUR_MS = 3_600_000
DAY_MS = 86_400_000

_SAFE = re.compile(r"[^0-9A-Za-z._-]")

MINUTE_SCHEMA = pa.schema([("ts", pa.int64()), ("avg", pa.float64()), ("min", pa.float64()), ("max", pa.float64()),
                           ("count", pa.int32()), ("last_str", pa.string())])
RAW_SCHEMA = pa.schema([("ts", pa.int64()), ("value", pa.float64())])


def _safe(s: str) -> str:
    """키 이름을 파일 경로로 안전하게 (구분자·상위 경로 차단). 원래 이름과 1:1 대응되도록 %XX 인코딩."""
    return "".join(c if not _SAFE.match(c) else f"%{ord(c):02X}" for c in s).replace("..", "%2E%2E")


def to_num(v):
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, str):
        s = v.strip()
        low = s.lower()
        if low == "true":
            return 1.0
        if low == "false":
            return 0.0
        try:
            f = float(s)
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def aggregate_minutes(points: list[tuple[int, object]]) -> dict[int, dict]:
    """원시 (ts, value) → 1분 버킷 집계."""
    out: dict[int, dict] = {}
    for ts, v in sorted(points, key=lambda p: p[0]):
        m = ts // MIN_MS * MIN_MS
        b = out.setdefault(m, {"sum": 0.0, "min": None, "max": None, "count": 0, "last_str": None})
        x = to_num(v)
        if x is None:
            b["last_str"] = None if v is None else str(v)
            continue
        b["sum"] += x
        b["count"] += 1
        b["min"] = x if b["min"] is None else min(b["min"], x)
        b["max"] = x if b["max"] is None else max(b["max"], x)
        b["last_str"] = None
    for m, b in out.items():
        b["avg"] = b["sum"] / b["count"] if b["count"] else None
    return out


class TsStore:
    def __init__(self, root: str, raw_retention_h: float = 48):
        self.root = root
        self.raw_retention_h = raw_retention_h

    # -- 경로 --------------------------------------------------------------------
    def _dir(self, kind: str, entity_id: str, key: str) -> str:
        return os.path.join(self.root, kind, _safe(entity_id), _safe(key))

    @staticmethod
    def _month(ts: int) -> str:
        return datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y%m")

    @staticmethod
    def _day(ts: int) -> str:
        return datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y%m%d")

    # -- 쓰기 --------------------------------------------------------------------
    def write_minutes(self, entity_id: str, key: str, buckets: dict[int, dict]) -> int:
        """1분 집계를 월 파일에 병합. 같은 분은 **덮어쓴다** — 수집은 항상 분 경계로 맞춘 완결된 분만
        넘기므로, 같은 구간을 다시 받아도(작업 재시도) 값이 중복되지 않는다."""
        by_month: dict[str, dict[int, dict]] = defaultdict(dict)
        for m, b in buckets.items():
            by_month[self._month(m)][m] = b
        d = self._dir("1m", entity_id, key)
        os.makedirs(d, exist_ok=True)
        for month, rows in by_month.items():
            path = os.path.join(d, f"{month}.parquet")
            merged: dict[int, tuple] = {}
            if os.path.exists(path):
                t = pq.read_table(path).to_pydict()
                for i, ts in enumerate(t["ts"]):
                    merged[ts] = (t["avg"][i], t["min"][i], t["max"][i], t["count"][i], t["last_str"][i])
            for ts, b in rows.items():
                merged[ts] = (b["avg"], b["min"], b["max"], b["count"], b["last_str"])
            keys = sorted(merged)
            cols = list(zip(*(merged[k] for k in keys)))
            table = pa.table({"ts": keys, "avg": list(cols[0]), "min": list(cols[1]), "max": list(cols[2]),
                              "count": list(cols[3]), "last_str": list(cols[4])}, schema=MINUTE_SCHEMA)
            tmp = path + ".tmp"
            pq.write_table(table, tmp, compression="zstd")
            os.replace(tmp, path)
        return len(buckets)

    def write_raw(self, entity_id: str, key: str, points: list[tuple[int, object]]) -> None:
        if self.raw_retention_h <= 0:
            return
        cutoff = int(time.time() * 1000) - int(self.raw_retention_h * HOUR_MS)
        by_day: dict[str, dict[int, float]] = defaultdict(dict)
        for ts, v in points:
            x = to_num(v)
            if x is not None and ts >= cutoff:
                by_day[self._day(ts)][ts] = x
        d = self._dir("raw", entity_id, key)
        os.makedirs(d, exist_ok=True)
        for day, rows in by_day.items():
            path = os.path.join(d, f"{day}.parquet")
            if os.path.exists(path):
                t = pq.read_table(path).to_pydict()
                rows = {**dict(zip(t["ts"], t["value"])), **rows}
            keys = sorted(rows)
            tmp = path + ".tmp"
            pq.write_table(pa.table({"ts": keys, "value": [rows[k] for k in keys]}, schema=RAW_SCHEMA), tmp)
            os.replace(tmp, path)
        # 보존 기간 지난 일 파일 삭제
        keep = self._day(cutoff)
        for f in os.listdir(d):
            if f.endswith(".parquet") and f[:8] < keep:
                os.remove(os.path.join(d, f))

    # -- 읽기 --------------------------------------------------------------------
    def _files(self, kind: str, entity_id: str, key: str, start: int, end: int) -> list[str]:
        d = self._dir(kind, entity_id, key)
        if not os.path.isdir(d):
            return []
        lo, hi = (self._month(start), self._month(end)) if kind == "1m" else (self._day(start), self._day(end))
        n = len(lo)
        return sorted(os.path.join(d, f) for f in os.listdir(d)
                      if f.endswith(".parquet") and lo <= f[:n] <= hi)

    def envelope(self, entity_id: str, key: str, start: int, end: int) -> dict | None:
        """[start, end) 의 최소·최대·숫자 값 개수·첫 시각 (1분 집계에서). 캐시에 없으면 None."""
        files = self._files("1m", entity_id, key, start, end)
        if not files:
            return None
        con = duckdb.connect()
        try:
            r = con.execute("SELECT min(min), max(max), sum(count), min(ts) FROM read_parquet(?)"
                            " WHERE ts >= ? AND ts < ? AND count > 0", [files, start, end]).fetchone()
        finally:
            con.close()
        if not r or r[2] is None:
            return None
        return {"min": r[0], "max": r[1], "count": int(r[2]), "first_ts": int(r[3])}

    def read(self, entity_id: str, key: str, start: int, end: int, bucket_ms: int) -> tuple[np.ndarray, np.ndarray]:
        """[start, end) 구간을 bucket_ms 간격 격자로 집계한 (버킷 시각, 평균) — 비어 있는 버킷은 반환하지 않음."""
        if bucket_ms < MIN_MS:
            files = self._files("raw", entity_id, key, start, end)
            if not files:
                return np.empty(0, dtype=np.int64), np.empty(0)
            sql = (f"SELECT (ts // {bucket_ms}) * {bucket_ms} AS b, avg(value) FROM read_parquet(?)"
                   f" WHERE ts >= ? AND ts < ? GROUP BY 1 ORDER BY 1")
        else:
            files = self._files("1m", entity_id, key, start, end)
            if not files:
                return np.empty(0, dtype=np.int64), np.empty(0)
            sql = (f"SELECT (ts // {bucket_ms}) * {bucket_ms} AS b, sum(avg * count) / sum(count) FROM read_parquet(?)"
                   f" WHERE ts >= ? AND ts < ? AND count > 0 GROUP BY 1 ORDER BY 1")
        con = duckdb.connect()
        try:
            rows = con.execute(sql, [files, start, end]).fetchall()
        finally:
            con.close()
        if not rows:
            return np.empty(0, dtype=np.int64), np.empty(0)
        return np.array([r[0] for r in rows], dtype=np.int64), np.array([r[1] for r in rows], dtype=float)

    def coverage(self) -> dict:
        """저장 현황: 시리즈 수, 파일 크기."""
        out = {"series_1m": 0, "series_raw": 0, "bytes": 0}
        for kind in ("1m", "raw"):
            base = os.path.join(self.root, kind)
            if not os.path.isdir(base):
                continue
            for ent in os.listdir(base):
                for key in os.listdir(os.path.join(base, ent)):
                    out[f"series_{kind}"] += 1
                    for f in os.listdir(os.path.join(base, ent, key)):
                        out["bytes"] += os.path.getsize(os.path.join(base, ent, key, f))
        return out
