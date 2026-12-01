"""Phase 5: 시계열 수집·캐시, 상관 분석, [C] 상관 변화, [F] 중복·공백, [K] 내보내기, [A] 360° 상관 Top."""

import csv
import io
import math

import numpy as np
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from thinglens import corr_service as cs
from thinglens.api.app import create_app
from thinglens.auth.users import create_user
from thinglens.db import connect
from thinglens.scheduler import queue as q
from thinglens.scheduler.worker import build_worker
from thinglens.tsstore import TsStore

from fake_tb import FakeTb

HOUR = 3_600_000


def noise(t, seed):
    x = math.sin(t * 12.9898e-3 + seed * 78.233) * 43758.5453
    return (x - math.floor(x)) - 0.5


def shared(t):  # 같은 라인 온도 센서가 함께 따르는 움직임 (하루 주기 + 불규칙한 공통 변화)
    return 20 + 3 * math.sin(2 * math.pi * t / 86_400_000) + 2 * math.sin(t / 19_000_000) + 1.5 * math.sin(t / 7_300_000)


def build(tb: FakeTb) -> dict:
    now = tb.now_ms
    c = tb.add_customer("Customer A")
    ids = {"cust": c}
    ids["line"] = tb.add_entity("ASSET", "Line-1", "Line", owner=c)
    temp = lambda off, seed: {"interval": 60, "gen": lambda t: f"{shared(t) + off + noise(t, seed):.4f}"}  # noqa: E731
    own = {"interval": 60, "gen": lambda t: f"{(shared(t) if t < now - 12 * HOUR else 22 + 4 * math.sin(t / 2_100_000) + 3 * math.sin(t / 900_000)) + noise(t, 3):.4f}"}
    hum = {"interval": 60, "gen": lambda t: f"{50 + 5 * math.sin(t / 5_000_000):.3f}"}
    ids["s1"] = tb.add_entity("DEVICE", "S1", "TempSensor", owner=c, ts={"temperature": temp(0.0, 1), "humidity": hum})
    ids["s2"] = tb.add_entity("DEVICE", "S2", "TempSensor", owner=c, ts={"temperature": temp(0.5, 2)})
    ids["s3"] = tb.add_entity("DEVICE", "S3", "TempSensor", owner=c, ts={"temperature": own, "humidity": hum})
    ids["s4"] = tb.add_entity("DEVICE", "S4", "TempSensor", owner=c,  # S1 의 복제에 가까움
                              ts={"temperature": {"interval": 60, "gen": lambda t: f"{shared(t) + noise(t, 1) + 0.02 * noise(t, 9):.4f}"},
                                  "humidity": hum})
    cur = lambda t: 12 + math.sin(t / 40_000) + 0.5 * math.sin(t / 13_000)  # noqa: E731
    ids["pump"] = tb.add_entity("DEVICE", "PUMP-1", "Pump", owner=c, ts={
        "current": {"interval": 1, "gen": lambda t: f"{cur(t):.4f}"},
        "p1_out": {"interval": 1, "gen": lambda t: f"{3 + 0.4 * (cur(t - 5000) - 12):.4f}"}})
    for k in ("s1", "s2", "s3", "s4", "pump"):
        tb.relate(ids["line"], ids[k])
    other = tb.add_customer("Customer B")
    ids["x"] = tb.add_entity("DEVICE", "X-1", "TempSensor", owner=other, ts={"temperature": temp(1.0, 7)})
    return ids


@pytest.fixture
def p5(conn, settings):
    settings.corr_baseline_days = 2.0
    settings.corr_current_hours = 12.0
    settings.ts_requests_per_task = 5          # 작업이 여러 번 이어지는지까지 검증
    tb = FakeTb("CE")
    ids = build(tb)
    w = build_worker(conn, settings, transport=tb.transport(), sleep=lambda s: None)
    w.run_until_idle()
    q.enqueue(conn, "CORR_CHECK", {}, q.PRIO_FINISH, "corr-check-test")
    w.run_until_idle()
    return tb, ids, w, TsStore(settings.ts_root, settings.raw_retention_h)


def test_ts_sync_stores_minutes_idempotently(conn, settings, p5):
    tb, ids, w, store = p5
    wm = conn.execute("SELECT key, last_ms FROM ts_watermark WHERE entity_id=?", (ids["s1"],)).fetchall()
    assert {r["key"] for r in wm} == {"temperature", "humidity"} and all(r["last_ms"] % 60_000 == 0 for r in wm)
    start = wm[0]["last_ms"] - int(settings.backfill_days_other * 86_400_000)
    ts, v = store.read(ids["s1"], "temperature", start, wm[0]["last_ms"], 60_000)
    assert len(ts) >= 2 * 1440 - 2
    # 같은 구간을 다시 받아도(워터마크 초기화) 값이 그대로 — 중복 합산 없음
    conn.execute("DELETE FROM ts_watermark WHERE entity_id=?", (ids["s1"],))
    q.enqueue(conn, "TS_SYNC", {"entity_id": ids["s1"]}, q.PRIO_TS_INCREMENTAL, "again")
    w.run_until_idle()
    ts2, v2 = store.read(ids["s1"], "temperature", start, wm[0]["last_ms"], 60_000)
    assert np.allclose(v[: len(v) - 1], v2[: len(v) - 1])
    # 작업당 요청 수 제한으로 이어받기 작업이 생겼고 모두 끝남
    assert conn.execute("SELECT COUNT(*) FROM sync_task WHERE kind='TS_SYNC' AND status='DONE'").fetchone()[0] > 6
    assert conn.execute("SELECT COUNT(*) FROM sync_task WHERE status IN ('PENDING','RUNNING')").fetchone()[0] == 0
    # 고빈도 키는 원시값도 보관 (지연 분석용)
    rts, _ = store.read(ids["pump"], "current", tb.now_ms - HOUR, tb.now_ms, 1_000)
    assert len(rts) > 3000


def test_correlation_analysis(conn, settings, p5):
    tb, ids, w, store = p5
    cat = cs.series_catalog(conn, None)
    line = [c for c in cat if c["parent_id"] == ids["line"] and c["semantic"] == "temperature"]
    assert len(line) == 4
    res = cs.run_analysis(conn, store, line, hours=24, resolution="10m")
    top = res["top_pairs"][0]
    assert {top["a_label"], top["b_label"]} == {"S1 · temperature", "S4 · temperature"} and top["r"] > 0.99
    assert top["significant"]
    s3 = [p for p in res["top_pairs"] if "S3" in p["a_label"] + p["b_label"]]
    s12 = [p for p in res["top_pairs"] if {p["a_label"][:2], p["b_label"][:2]} == {"S1", "S2"}][0]
    assert s12["r"] > 0.9 and max(abs(p["r"]) for p in s3) < s12["r"] - 0.1   # 24시간 중 절반을 따로 움직임
    # 최근 12시간만 보면 S3 이 형제 이탈로 잡힘
    res12 = cs.run_analysis(conn, store, line, hours=12, resolution="10m")
    assert [d["label"] for d in res12["sibling_deviation"]] == ["S3 · temperature"]
    with pytest.raises(ValueError):
        cs.run_analysis(conn, store, line, hours=48, resolution="1s")   # 고해상도는 6시간 이내


def test_lag_detection_high_resolution(conn, p5):
    tb, ids, w, store = p5
    cat = {c["id"]: c for c in cs.series_catalog(conn, None)}
    d = cs.pair_detail(store, cat[f'{ids["pump"]}:current'], cat[f'{ids["pump"]}:p1_out'], hours=0.5, resolution="1s")
    assert d["lag_seconds"] == 5 and d["r_at_lag"] > 0.99      # p1_out 이 current 를 5초 늦게 따라감
    d10 = cs.pair_detail(store, cat[f'{ids["pump"]}:current'], cat[f'{ids["pump"]}:p1_out'], hours=1, resolution="1m")
    assert d10["lag_seconds"] == 0                             # 1분 집계로는 5초 지연이 안 보임 → 고해상도 모드가 필요한 이유


def test_corr_check_events_redundancy_gaps(conn, p5):
    tb, ids, w, store = p5
    ev = conn.execute("SELECT * FROM corr_event WHERE resolved_ms IS NULL").fetchall()
    assert [(e["entity_id"], e["pattern"]) for e in ev] == [(ids["s3"], "SINGLE")]
    assert "따로 움직입니다" in ev[0]["message"]
    red = cs.redundant_pairs(conn, None)
    assert [{r["a"], r["b"]} for r in red if r["semantic"] == "temperature"] == [{"S1", "S4"}]
    g = cs.gaps(conn, None)
    assert [(x["entity"], x["semantic"]) for x in g] == [("S2", "humidity")]
    # 회복하면 이벤트 종료
    tb.entities[ids["s3"]]["ts"]["temperature"] = {"interval": 60, "gen": lambda t: f"{shared(t) + noise(t, 3):.4f}"}
    conn.execute("DELETE FROM ts_watermark WHERE entity_id=?", (ids["s3"],))
    q.enqueue(conn, "TS_SYNC", {"entity_id": ids["s3"]}, q.PRIO_TS_INCREMENTAL, "redo")
    q.enqueue(conn, "CORR_CHECK", {}, q.PRIO_FINISH, "corr-check-2")
    w.run_until_idle()
    assert conn.execute("SELECT COUNT(*) FROM corr_event WHERE resolved_ms IS NULL").fetchone()[0] == 0


def test_api_scope_export_and_360(settings, conn, p5):
    tb, ids, w, store = p5
    create_user(conn, "analyst", "analyst-pass", "ANALYST")
    create_user(conn, "cust-b", "cust-b-pass", "CUSTOMER_VIEWER", [conn.execute(
        "SELECT owner_id FROM entity WHERE id=?", (ids["x"],)).fetchone()[0]])
    api = TestClient(create_app(settings))
    h = {"Authorization": "Bearer " + api.post("/api/auth/login", json={"login": "analyst", "password": "analyst-pass"}).json()["token"]}
    res = api.post("/api/analysis/correlation", headers=h, json={"asset_id": ids["line"], "semantics": ["temperature"],
                                                                "hours": 24, "resolution": "10m"}).json()
    assert len(res["series"]) == 4 and res["significant_pairs"] >= 1
    assert api.post("/api/analysis/correlation", headers=h, json={"asset_id": ids["line"], "hours": 24,
                                                                 "resolution": "nope"}).status_code == 400
    ev = api.get("/api/analysis/events", headers=h).json()
    assert ev[0]["entity"] == "S3" and ev[0]["semantic_ko"] == "온도"
    red = api.get("/api/analysis/redundancy", headers=h).json()
    assert [{r["a"], r["b"]} for r in red if r["semantic"] == "temperature"] == [{"S1", "S4"}]
    assert {r["semantic"] for r in red} == {"temperature", "humidity"}   # 가짜 데이터의 습도는 세 센서가 완전히 같은 값
    top = {(t["entity"], t["key"]): t for t in api.get(f'/api/entities/{ids["s1"]}/correlated', headers=h).json()}
    assert top[("S4", "temperature")]["r"] > 0.95 and top[("S3", "temperature")]["r"] < top[("S4", "temperature")]["r"]
    sid = f'{ids["s1"]}:temperature,{ids["s2"]}:temperature'
    csv_text = api.get(f"/api/timeseries/export?series={sid}&hours=24&resolution=1h", headers=h).text.lstrip("﻿")
    rows = list(csv.reader(io.StringIO(csv_text)))
    assert rows[0] == ["ts", "time_utc", "S1 · temperature", "S2 · temperature"] and 23 <= len(rows) - 1 <= 24
    pqb = api.get(f"/api/timeseries/export?series={sid}&hours=24&resolution=1h&fmt=parquet", headers=h).content
    assert pq.read_table(io.BytesIO(pqb)).num_columns == 3
    st = api.get("/api/scheduler", headers=h).json()
    assert st["ts_store"]["series_1m"] >= 8 and st["ts_backlog"] == 0
    # 고객 B 담당자는 Line-1(고객 A) 시리즈를 볼 수 없음
    hb = {"Authorization": "Bearer " + api.post("/api/auth/login", json={"login": "cust-b", "password": "cust-b-pass"}).json()["token"]}
    assert {s["name"] for s in api.get("/api/timeseries/series", headers=hb).json()} == {"X-1"}
    assert api.post("/api/analysis/correlation", headers=hb, json={"series": [f'{ids["s1"]}:temperature'],
                                                                  "hours": 24}).status_code == 400
    assert api.get(f'/api/entities/{ids["s1"]}/correlated', headers=hb).status_code == 404
