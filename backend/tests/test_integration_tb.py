"""실제 테스트 ThingsBoard(deploy/test-env + tools/seed_thingsboard.py 시드)를 대상으로 한 통합 테스트.

실행:
  THINGLENS_IT_TB_URL=http://localhost:8080 pytest -m integration
"""

import os
import time

import pytest

from thinglens.db import connect
from thinglens.scheduler.worker import build_worker

TB_URL = os.environ.get("THINGLENS_IT_TB_URL")
pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(not TB_URL, reason="THINGLENS_IT_TB_URL 미설정 (테스트 TB 필요)")]


def _assert_cycle_done(conn):
    """TB 연결 실패 등으로 동기화가 끝나지 않았으면 원인을 보여주며 즉시 실패."""
    cyc = conn.execute("SELECT status FROM sync_cycle ORDER BY id DESC").fetchone()
    errors = [r[0] for r in conn.execute("SELECT DISTINCT last_error FROM sync_task WHERE last_error IS NOT NULL")]
    assert cyc is not None and cyc[0] == "DONE", f"동기화 미완료 (TB 접속 확인): {errors[:3]}"


def test_full_cycle_against_real_tb(tmp_path, settings):
    settings.tb_url = TB_URL
    settings.tb_username = os.environ.get("THINGLENS_IT_TB_USER", "tenant@thingsboard.org")
    settings.tb_password = os.environ.get("THINGLENS_IT_TB_PASSWORD", "tenant")
    settings.rate_max = 10.0
    settings.page_size = 100
    conn = connect(str(tmp_path / "it.db"))
    w = build_worker(conn, settings)
    t0 = time.monotonic()
    w.run_until_idle()
    elapsed = time.monotonic() - t0

    cyc = conn.execute("SELECT * FROM sync_cycle").fetchone()
    assert cyc["status"] == "DONE"
    ent = {r["name"]: r for r in conn.execute("SELECT * FROM entity WHERE deleted_ms IS NULL")}
    for name in ("Plant-1", "Line-A", "Line-B", "TS-A1", "PUMP-A1", "METER-A1", "TS-X1", "OLD-1"):
        assert name in ent, name

    def tier(dev, key):
        r = conn.execute("SELECT tier, interval_s FROM key_profile WHERE entity_id=? AND key=?",
                         (ent[dev]["id"], key)).fetchone()
        return r["tier"] if r else None

    assert tier("PUMP-A1", "current") == "high"
    assert tier("PUMP-A1", "p1_out") == "high"
    assert tier("PUMP-A1", "status") == "low"         # 불규칙 보고
    assert tier("TS-A1", "temperature") == "mid"
    assert tier("TS-A2", "temp") == "mid"             # 이름 변형 키
    assert tier("METER-A1", "energy_kwh") == "low"
    assert tier("OLD-1", "temperature") == "inactive"

    contains = {(r["from_id"], r["to_id"]) for r in conn.execute("SELECT * FROM relation WHERE rel_type='Contains'")}
    assert (ent["Line-A"]["id"], ent["TS-A1"]["id"]) in contains
    assert (ent["Plant-1"]["id"], ent["Line-A"]["id"]) in contains
    assert not [p for p in contains if ent["TS-X1"]["id"] in p]  # 누락 관계 시나리오
    loc = conn.execute("SELECT value_json FROM attribute WHERE entity_id=? AND scope='SERVER_SCOPE' AND key='location'",
                       (ent["TS-A5"]["id"],)).fetchone()[0]
    assert loc == '"Line-B"'                          # 속성 불일치 시나리오 원천 데이터

    # 시계열은 원시값(samples)과 구간 1개짜리 범위 집계(envelope)만 — 요청 로그 카테고리로 확인
    cats = {r[0] for r in conn.execute("SELECT DISTINCT category FROM tb_request_log")}
    assert cats <= {"auth", "entity_list", "relations", "attributes", "keys", "samples", "envelope", "groups"}
    n_req = conn.execute("SELECT COUNT(*) FROM tb_request_log").fetchone()[0]
    print(f"\n엔티티 {len(ent)}개, 요청 {n_req}건, {elapsed:.1f}초")


# 시드 키의 정답 (tools/seed_thingsboard.py 시나리오)
SEED_TRUTH = {
    ("TempSensor", "temperature"): ("temperature", "continuous"),
    ("TempSensor", "temp"): ("temperature", "continuous"),
    ("TempSensor", "Temperature_C"): ("temperature", "continuous"),
    ("TempSensor", "humidity"): ("humidity", "continuous"),
    ("TempSensor", "battery"): ("battery", "continuous"),
    ("PumpController", "current"): ("current", "continuous"),
    ("PumpController", "status"): ("status", "binary"),
    ("EnergyMeter", "power_kw"): ("power", "continuous"),
    ("EnergyMeter", "energy_kwh"): ("energy", "counter"),
}
UNCLEAR_TRUTH = {("PumpController", "p1_out"): "pressure"}  # 이름만으로는 불명확한 키


def test_phase2_semantics_and_quality_against_real_tb(tmp_path, settings):
    settings.tb_url = TB_URL
    settings.tb_username = os.environ.get("THINGLENS_IT_TB_USER", "tenant@thingsboard.org")
    settings.tb_password = os.environ.get("THINGLENS_IT_TB_PASSWORD", "tenant")
    settings.rate_max = 10.0
    settings.page_size = 100
    conn = connect(str(tmp_path / "it2.db"))
    w = build_worker(conn, settings)
    t0 = time.monotonic()
    w.run_until_idle()
    elapsed = time.monotonic() - t0
    _assert_cycle_done(conn)
    rows = conn.execute("SELECT e.name, e.profile, a.key, a.data_type, a.semantic, a.status, a.confidence"
                        " FROM key_analysis a JOIN entity e ON e.id=a.entity_id WHERE a.source='TS'").fetchall()
    typed = sem_ok = n = 0
    misses = []
    for r in rows:
        truth = SEED_TRUTH.get((r["profile"], r["key"]))
        if not truth or r["name"] == "OLD-1":
            continue
        n += 1
        typed += r["data_type"] == truth[1]
        ok = r["semantic"] == truth[0] and r["status"] in ("AUTO", "CONFIRMED")
        sem_ok += ok
        if not ok or r["data_type"] != truth[1]:
            misses.append(dict(r))
    print(f"\n키 {n}개: 종류 정확도 {typed / n:.0%}, 의미(자동 판정) 정확도 {sem_ok / n:.0%}, {elapsed:.1f}초")
    for m in misses:
        print("  불일치:", m)
    assert typed / n >= 0.95
    assert sem_ok / n >= 0.85
    unclear = conn.execute("SELECT semantic, status FROM key_analysis WHERE key='p1_out'").fetchall()
    assert all(u["semantic"] == "pressure" and u["status"] == "REVIEW" for u in unclear)  # 후보 제시 + 검토 대기

    def checks(name, key):
        return {r[0] for r in conn.execute(
            "SELECT f.check_type FROM quality_finding f JOIN entity e ON e.id=f.entity_id"
            " WHERE e.name=? AND f.key=? AND f.resolved_ms IS NULL", (name, key))}
    assert "FLATLINE" in checks("TS-A4", "temperature")          # 값 고정 센서
    assert "OUT_OF_RANGE" in checks("TS-B2", "humidity")        # 7일 중 15번뿐인 130% 스파이크
    assert "NO_DATA" in checks("OLD-1", "temperature")          # 40일 전 값 1개
    assert checks("TS-A1", "temperature") == set()              # 정상 센서는 오탐 없음
    agg_reqs = conn.execute("SELECT COUNT(*) FROM tb_request_log WHERE category='envelope'").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM tb_request_log").fetchone()[0]
    print(f"  TB 요청 {total}건 (범위 집계 {agg_reqs}건)")


def test_phase3_topology_against_real_tb(tmp_path, settings):
    from fastapi.testclient import TestClient
    from thinglens.api.app import create_app
    from thinglens.auth.users import create_user
    settings.tb_url = TB_URL
    settings.tb_username = os.environ.get("THINGLENS_IT_TB_USER", "tenant@thingsboard.org")
    settings.tb_password = os.environ.get("THINGLENS_IT_TB_PASSWORD", "tenant")
    settings.rate_max = 10.0
    settings.page_size = 100
    settings.db_path = str(tmp_path / "it3.db")
    conn = connect(settings.db_path)
    build_worker(conn, settings).run_until_idle()
    _assert_cycle_done(conn)
    create_user(conn, "admin", "admin-pass-1", "ADMIN")
    api = TestClient(create_app(settings))
    h = {"Authorization": "Bearer " + api.post("/api/auth/login", json={"login": "admin", "password": "admin-pass-1"}).json()["token"]}
    t0 = time.monotonic()
    t = api.get("/api/topology", headers=h).json()
    took = time.monotonic() - t0
    names = {i["entity_name"] for i in t["issues"] if i["type"] == "NO_RELATION"}
    assert {"TS-X1", "OLD-1"} <= names                              # 시드 '누락 관계' 시나리오
    assert not [i for i in t["issues"] if i["type"] in ("CYCLE", "MULTI_PARENT")]
    tree = api.get("/api/topology/tree", headers=h).json()
    plant = [r for r in tree["roots"] if r["name"] == "Plant-1"][0]
    assert {c["name"] for c in plant["children"]} == {"Line-A", "Line-B"}
    a1 = [n for n in t["nodes"] if n["name"] == "TS-A1"][0]
    t1 = time.monotonic()
    o = api.get(f"/api/entities/{a1['id']}/overview", headers=h).json()
    took360 = time.monotonic() - t1
    assert [p["name"] for p in o["path"]] == ["Plant-1", "Line-A"]
    assert {"TS-A2", "TS-A3", "TS-A4", "TS-A5", "PUMP-A1", "METER-A1"} == {s["name"] for s in o["siblings"]}
    a4 = [n for n in t["nodes"] if n["name"] == "TS-A4"][0]
    o4 = api.get(f"/api/entities/{a4['id']}/overview", headers=h).json()
    assert any("고정" in s for s in o4["summary"])                    # 값 고정 품질 문제가 요약에 포함
    print(f"\n그래프 응답 {took * 1000:.0f}ms, 360° 응답 {took360 * 1000:.0f}ms, 이슈 {len(t['issues'])}건")
    assert took360 < 2.0


def test_phase4_consistency_against_real_tb(tmp_path, settings):
    from fastapi.testclient import TestClient
    from thinglens.api.app import create_app
    from thinglens.auth.users import create_user
    settings.tb_url = TB_URL
    settings.tb_username = os.environ.get("THINGLENS_IT_TB_USER", "tenant@thingsboard.org")
    settings.tb_password = os.environ.get("THINGLENS_IT_TB_PASSWORD", "tenant")
    settings.rate_max = 10.0
    settings.page_size = 100
    settings.db_path = str(tmp_path / "it4.db")
    conn = connect(settings.db_path)
    build_worker(conn, settings).run_until_idle()
    _assert_cycle_done(conn)
    create_user(conn, "admin", "admin-pass-1", "ADMIN")
    api = TestClient(create_app(settings))
    h = {"Authorization": "Bearer " + api.post("/api/auth/login", json={"login": "admin", "password": "admin-pass-1"}).json()["token"]}
    c = api.get("/api/consistency", headers=h).json()
    got = {(i["type"], i["entity_name"], i["key"]) for i in c["issues"]}
    print("\n정합성 이슈:", c["by_type"])
    assert ("POINTS_ELSEWHERE", "TS-A5", "location") in got            # 시드 '속성 불일치' 시나리오
    assert {("MISSING_KEY", "TS-X1", "SERVER_SCOPE.location"), ("MISSING_KEY", "OLD-1", "SERVER_SCOPE.location")} <= got
    assert not [g for g in got if g[0] in ("POINTS_ELSEWHERE", "INHERIT_MISMATCH") and g[1] != "TS-A5"]  # 오탐 없음
    assert not [g for g in got if g[0] == "MISSING_KEY" and g[1] in ("TS-A2", "TS-A3")]  # 이름만 다른 온도 키는 누락 아님
    inactive = {g[1] for g in got if g[0] == "INACTIVE"}
    assert "OLD-1" in inactive and "TS-A1" not in inactive                # 최근 데이터가 있으면 활성
    props = {p["id"]: p for p in api.get("/api/naming/proposals", headers=h).json()}
    t = props["TS:temperature"]
    assert t["proposed_key"] == "temperature" and {r["from"] for r in t["renames"]} == {"temp", "Temperature_C"}


def test_phase5_timeseries_and_correlation_against_real_tb(tmp_path, settings):
    from fastapi.testclient import TestClient
    from thinglens.api.app import create_app
    from thinglens.auth.users import create_user
    settings.tb_url = TB_URL
    settings.tb_username = os.environ.get("THINGLENS_IT_TB_USER", "tenant@thingsboard.org")
    settings.tb_password = os.environ.get("THINGLENS_IT_TB_PASSWORD", "tenant")
    settings.rate_max = 20.0
    settings.page_size = 100
    settings.db_path = str(tmp_path / "it5.db")
    settings.ts_root = str(tmp_path / "ts")
    settings.backfill_days_high = 0.3      # 시드 1초 데이터 6시간 포함
    settings.backfill_days_other = 8.0     # 시드 1분 데이터 7일 포함
    settings.ts_requests_per_task = 200
    settings.corr_baseline_days = 7
    conn = connect(settings.db_path)
    t0 = time.time()
    build_worker(conn, settings).run_until_idle()
    _assert_cycle_done(conn)
    pending = conn.execute("SELECT COUNT(*) FROM sync_task WHERE kind='TS_SYNC' AND status!='DONE'").fetchone()[0]
    assert pending == 0
    print(f"\n수집+분석 {time.time() - t0:.0f}s")
    create_user(conn, "admin", "admin-pass-1", "ADMIN")
    api = TestClient(create_app(settings))
    h = {"Authorization": "Bearer " + api.post("/api/auth/login", json={"login": "admin", "password": "admin-pass-1"}).json()["token"]}
    eid = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM entity")}

    # [C] 상관 변화: TS-A3 (최근 2일 형제와 상관 붕괴)
    ev = api.get("/api/analysis/events", headers=h).json()
    print("상관 변화:", [(e["entity"], e["key"], e["pattern"], e["r_base"], e["r_now"]) for e in ev])
    assert any(e["entity"] == "TS-A3" and e["key"] == "Temperature_C" and e["pattern"] == "SINGLE" for e in ev)
    assert not [e for e in ev if e["entity"] in ("TS-A1", "TS-A2", "TS-A5")]

    # 지연 상관: PUMP-A1 p1_out 이 current 를 5초 늦게 따라감 (1초 해상도)
    d = api.post("/api/analysis/pair", headers=h, json={
        "a": f'{eid["PUMP-A1"]}:current', "b": f'{eid["PUMP-A1"]}:p1_out', "hours": 6, "resolution": "1s"}).json()  # 시드 후 6시간 안에 실행
    print("지연:", d["lag_seconds"], d["r_at_lag"])
    assert d["lag_seconds"] == 5 and d["r_at_lag"] > 0.9

    # [F] 중복 센서와 측정 공백
    red = api.get("/api/analysis/redundancy", headers=h).json()
    pairs = {frozenset((x["a"], x["b"])) for x in red if x["semantic"] == "temperature"}
    print("중복:", [(x["a"], x["b"], x["semantic"], x["residual"]) for x in red])
    assert frozenset(("TS-A1", "TS-A5")) in pairs and len(pairs) == 1
    gp = {(g["entity"], g["semantic"]) for g in api.get("/api/analysis/gaps", headers=h).json()}
    print("공백:", sorted(gp))
    assert ("TS-A5", "battery") in gp

    # 상관 행렬: Line-A 온도
    m = api.post("/api/analysis/correlation", headers=h, json={
        "asset_id": eid["Line-A"], "semantics": ["temperature"], "hours": 24 * 5, "resolution": "10m",
        "remove_daily": True}).json()
    names = [s["label"].split(" · ")[0] for s in m["series"]]
    excl = {x["label"].split(" · ")[0] for x in m["excluded"]}
    assert {"TS-A1", "TS-A2", "TS-A3", "TS-A5"} <= set(names) and ("TS-A4" in excl or "TS-A4" in names)

    # [A] 360°: TS-A1 과 가장 닮은 시리즈는 TS-A5 온도
    top = api.get(f'/api/entities/{eid["TS-A1"]}/correlated', headers=h).json()
    assert not [t for t in top if t["semantic"] == "battery"]
    temp = [t for t in top if t["semantic"] == "temperature"]
    print("TS-A1 상관 Top:", [(t["entity"], t["key"], t["r"]) for t in top[:5]])
    assert temp and temp[0]["entity"] == "TS-A5"

    # [K] 내보내기
    r = api.get("/api/timeseries/export", headers=h, params={
        "series": f'{eid["TS-A1"]}:temperature,{eid["TS-A5"]}:temperature', "hours": 24, "resolution": "1h"})
    assert r.status_code == 200
    lines = r.content.decode("utf-8-sig").strip().splitlines()
    assert len(lines) >= 24 and "TS-A1" in lines[0]
