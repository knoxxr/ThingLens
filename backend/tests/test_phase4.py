"""Phase 4: 속성 정합성 + 표준 키 이름 제안."""

import csv
import io

import pytest
from fastapi.testclient import TestClient

from thinglens import consistency as cons
from thinglens.api.app import create_app
from thinglens.auth.users import create_user
from thinglens.scheduler import queue as q
from thinglens.topology import Topology

NOW = 1_800_000_000_000
DAY = 86_400_000


def ent(eid, et="DEVICE", profile="P"):
    return {"id": eid, "entity_type": et, "name": eid, "profile": profile, "owner_id": None, "owner_name": None}


@pytest.fixture
def topo():
    nodes = {n["id"]: n for n in [ent("Plant-1", "ASSET", "Site"), ent("Line-A", "ASSET", "Line"),
                                  ent("Line-B", "ASSET", "Line"), *[ent(f"D{i}") for i in range(1, 7)]]}
    edges = [("Plant-1", "Line-A", "Contains"), ("Plant-1", "Line-B", "Contains")]
    edges += [("Line-A", f"D{i}", "Contains") for i in range(1, 6)] + [("Line-B", "D6", "Contains")]
    return Topology(nodes, edges, {"Contains"})


def test_inheritance(topo):
    attrs = {"Plant-1": {"site": "Plant-1"}, "Line-A": {"location": "Line-A"}, "Line-B": {"location": "Line-B"},
             "D1": {"location": " line-a ", "site": "Plant-1"},   # 대소문자·공백 차이는 같은 값
             "D2": {"location": "Line-B"},                        # 다른 에셋을 가리킴 (+ 상위와 불일치)
             "D3": {"location": "Hall-3"},                        # 상위와 불일치
             "D4": {"site": "Plant-9"},                           # 조부모(Plant-1)의 site 와 불일치
             "D5": {"memo": "Line-B"}}                            # 검사 대상 키 아님
    got = {(i.type, i.entity_id, i.key) for i in cons.inheritance_issues(topo, attrs, cons.DEFAULT_RULES["inherit_keys"])}
    assert got == {("POINTS_ELSEWHERE", "D2", "location"), ("INHERIT_MISMATCH", "D3", "location"),
                   ("INHERIT_MISMATCH", "D4", "site")}


def test_templates_and_missing_keys():
    members = {"DEVICE:P": ["a", "b", "c", "d"], "DEVICE:Q": ["x", "y"]}
    full = {"ATTR:SERVER_SCOPE.location", "TS:temperature"}
    keys_of = {"a": full, "b": full, "c": full | {"TS:extra"}, "d": set(), "x": full, "y": set()}
    tpl = cons.profile_templates(members, keys_of, 0.7, 3)
    p = {r["key"]: r for r in tpl["DEVICE:P"]}
    assert p["TS:temperature"]["coverage"] == 0.75 and p["TS:temperature"]["required"]
    assert not p["TS:extra"]["required"]
    issues = cons.missing_key_issues(tpl, members, keys_of, {})
    assert {(i.entity_id, i.key) for i in issues} == {("d", "SERVER_SCOPE.location"), ("d", "temperature")}  # Q 는 2개라 판단 안 함
    # d 가 같은 의미를 다른 이름(temp)으로 측정 중이면 '누락' 아님 — 이름 문제는 표준 키 이름 제안에서 다룸
    sem = {(i, "temperature"): "temperature" for i in "abc"} | {("d", "temp"): "temperature"}
    issues = cons.missing_key_issues(tpl, members, keys_of, {}, sem)
    assert {(i.entity_id, i.key) for i in issues} == {("d", "SERVER_SCOPE.location")}


def test_coordinates(topo):
    base = (37.5000, 127.0000)
    attrs = {"Line-A": {"latitude": base[0], "longitude": base[1]},
             "D1": {"lat": 37.5009, "lng": 127.0000}, "D2": {"lat": 37.5010, "lng": 127.0005},
             "D3": {"lat": 37.5011, "lng": 127.0002}, "D4": {"lat": 37.5200, "lng": 127.0000},   # 약 2.2km: 형제보다 유독 멂
             "D5": {"lat": 200, "lng": 127.0}}
    got = {(i.type, i.entity_id) for i in cons.coordinate_issues(topo, attrs, 5.0)}
    assert got == {("COORD_FAR", "D4"), ("COORD_INVALID", "D5")}
    attrs["D4"] = {"lat": 37.95, "lng": 127.0}   # 약 50km: 기준 초과
    far = [i for i in cons.coordinate_issues(topo, attrs, 5.0) if i.entity_id == "D4"][0]
    assert far.detail["distance_km"] > 49 and "기준 5km 초과" in far.message
    assert abs(cons.haversine_km((37.5, 127.0), (37.5, 128.0)) - 88.4) < 1


def test_inactivity():
    devs = {i: {"name": i} for i in ("A", "B", "C", "D")}
    attrs = {"A": {"active": False, "lastActivityTime": NOW - 10 * DAY}, "B": {"active": False},
             "C": {"active": True}, "D": {}}
    got = {i.entity_id for i in cons.inactivity_issues(devs, attrs, {"B": NOW - 3_600_000}, NOW, 7)}
    assert got == {"A", "D"}   # B 는 TB 비활성이지만 최근 데이터가 있음, C 는 활성


def test_naming_proposals():
    ts = [{"entity_id": f"e{i}", "profile": "TempSensor", "key": "temperature", "semantic": "temperature", "unit": "°C",
           "status": "AUTO"} for i in range(3)]
    ts += [{"entity_id": "t1", "profile": "TempSensor", "key": "temp", "semantic": "temperature", "unit": "°C", "status": "AUTO"},
           {"entity_id": "t2", "profile": "TempSensor", "key": "Temperature_C", "semantic": "temperature", "unit": "°C", "status": "AUTO"},
           {"entity_id": "u1", "profile": "X", "key": "t9", "semantic": "temperature", "unit": "°C", "status": "REVIEW"},  # 검토 중은 제외
           {"entity_id": "h1", "profile": "TempSensor", "key": "humidity", "semantic": "humidity", "unit": "%", "status": "AUTO"}]
    attrs = [{"entity_id": f"e{i}", "profile": "P", "scope": "SERVER_SCOPE", "key": "location"} for i in range(3)]
    attrs += [{"entity_id": "a1", "profile": "P", "scope": "SERVER_SCOPE", "key": "Location"},
              {"entity_id": "a2", "profile": "P", "scope": "SERVER_SCOPE", "key": "loc"}]
    props = {p["id"]: p for p in cons.naming_proposals(ts, attrs)}
    t = props["TS:temperature"]
    assert t["proposed_key"] == "temperature" and t["proposed_unit"] == "°C"
    assert {(r["entity_id"], r["from"]) for r in t["renames"]} == {("t1", "temp"), ("t2", "Temperature_C")}
    assert "TS:humidity" not in props                                  # 이름이 하나뿐
    a = props["ATTR:location"]
    assert a["proposed_key"] == "location" and {r["from"] for r in a["renames"]} == {"Location", "loc"}


# -- API ---------------------------------------------------------------------------
@pytest.fixture
def api4(settings, conn, worker, fleet, tb):
    tb.entities[fleet["ts_b1"]]["attrs"] = {"SERVER_SCOPE": {"location": "Line-A"}}          # Line-B 아래인데 Line-A
    tb.entities[fleet["line_b"]]["attrs"] = {"SERVER_SCOPE": {"location": "Line-B"}}
    tb.entities[fleet["pump_a"]]["ts"]["temp"] = 60                                          # 온도 키 이름 변형
    worker.run_until_idle()
    create_user(conn, "admin", "admin-pass-1", "ADMIN")
    create_user(conn, "analyst", "analyst-pass", "ANALYST")
    create_user(conn, "cust-a", "cust-a-pass", "CUSTOMER_VIEWER", [fleet["cust_a"]])
    return TestClient(create_app(settings))


def hdr(api, u, pw):
    return {"Authorization": "Bearer " + api.post("/api/auth/login", json={"login": u, "password": pw}).json()["token"]}


def test_consistency_api_rules_and_scope(api4, fleet):
    h = hdr(api4, "admin", "admin-pass-1")
    c = api4.get("/api/consistency", headers=h).json()
    pe = [i for i in c["issues"] if i["type"] == "POINTS_ELSEWHERE"]
    assert [(i["entity_name"], i["key"]) for i in pe] == [("TS-B1", "location")]
    assert c["rules"]["coverage_threshold"] == 0.8
    # 규칙 변경: location 을 검사 대상에서 빼면 이슈 사라짐
    a = hdr(api4, "analyst", "analyst-pass")
    body = {**c["rules"], "inherit_keys": ["site"]}
    assert api4.put("/api/consistency/rules", headers=a, json=body).status_code == 403
    assert api4.put("/api/consistency/rules", headers=h, json={**body, "coverage_threshold": 2}).status_code == 400
    assert api4.put("/api/consistency/rules", headers=h, json=body).status_code == 200
    assert not [i for i in api4.get("/api/consistency", headers=h).json()["issues"] if i["type"] == "POINTS_ELSEWHERE"]
    cust = hdr(api4, "cust-a", "cust-a-pass")
    names = {i["entity_name"] for i in api4.get("/api/consistency", headers=cust).json()["issues"]}
    assert "TS-B1" not in names
    tpl = api4.get("/api/consistency/templates", headers=h).json()
    assert {p["profile"] for p in tpl["profiles"]} >= {"DEVICE:TempSensor", "ASSET:Line"}


def test_naming_decision_and_exports(api4, fleet):
    a = hdr(api4, "analyst", "analyst-pass")
    props = {p["id"]: p for p in api4.get("/api/naming/proposals", headers=a).json()}
    t = props["TS:temperature"]
    assert t["status"] == "PROPOSED" and t["proposed_key"] == "temperature"
    assert [r["entity_name"] for r in t["renames"]] == ["PUMP-A"]
    # 표준 이름을 고쳐서 채택
    assert api4.post("/api/naming/decisions", headers=a, json={"id": "TS:temperature", "status": "ACCEPTED",
                                                               "proposed_key": "temp_c", "proposed_unit": "°C"}).json()["ok"]
    t = {p["id"]: p for p in api4.get("/api/naming/proposals", headers=a).json()}["TS:temperature"]
    assert t["status"] == "ACCEPTED" and t["proposed_key"] == "temp_c" and len(t["renames"]) == 4  # temperature 3개 + temp 1개
    rows = list(csv.reader(io.StringIO(api4.get("/api/consistency/export.csv?kind=renames", headers=a).text.lstrip("﻿"))))
    assert rows[0][:2] == ["엔티티", "엔티티 ID"] and {r[4] for r in rows[1:]} == {"temperature", "temp"}
    issues = api4.get("/api/consistency/export.csv?kind=issues", headers=a)
    assert issues.headers["content-type"].startswith("text/csv") and "TS-B1" in issues.text
    api4.post("/api/naming/decisions", headers=a, json={"id": "TS:temperature", "status": "PROPOSED"})
    assert {p["id"]: p for p in api4.get("/api/naming/proposals", headers=a).json()}["TS:temperature"]["status"] == "PROPOSED"
    cust = hdr(api4, "cust-a", "cust-a-pass")
    assert api4.post("/api/naming/decisions", headers=cust, json={"id": "TS:temperature", "status": "ACCEPTED"}).status_code == 403


def test_overview_includes_consistency(api4, fleet):
    h = hdr(api4, "admin", "admin-pass-1")
    o = api4.get(f"/api/entities/{fleet['ts_b1']}/overview", headers=h).json()
    assert [i["type"] for i in o["consistency_issues"]] == ["POINTS_ELSEWHERE"]
