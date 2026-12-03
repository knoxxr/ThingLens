"""화면에서 입력하는 ThingsBoard 연결 설정: 암호화 저장, 워커 즉시 적용, API 권한·감사, 연결 시험."""

import dataclasses
import json
import os

import pytest
from fastapi.testclient import TestClient

from thinglens import tbconn
from thinglens.api.app import create_app
from thinglens.auth.users import create_user
from thinglens.scheduler.worker import build_worker


def test_save_encrypts_password_and_never_exposes_it(conn, settings):
    with pytest.raises(ValueError, match="비밀번호"):
        tbconn.save(conn, settings, url="http://tb.test", username="reader", password=None, verify_tls=True, by="a")
    with pytest.raises(ValueError, match="http"):
        tbconn.save(conn, settings, url="tb.test", username="reader", password="pw", verify_tls=True, by="a")
    out = tbconn.save(conn, settings, url="http://tb.test/", username=" reader ", password="s3cret-pw",
                      verify_tls=False, by="admin")
    assert out == out | {"source": "ui", "url": "http://tb.test", "username": "reader", "password_set": True,
                         "verify_tls": False, "updated_by": "admin"}
    assert "password" not in out
    raw = conn.execute("SELECT value_json FROM app_setting WHERE key='tb_connection'").fetchone()[0]
    assert "s3cret-pw" not in raw
    assert os.path.exists(tbconn.secret_key_path(settings))
    assert tbconn.load(conn, settings)["password"] == "s3cret-pw"
    # 비밀번호를 비우면 기존 값 유지, 저장할 때마다 버전이 바뀜
    v1 = tbconn.version(conn)
    tbconn.save(conn, settings, url="http://tb.test", username="reader2", password="", verify_tls=True, by="admin")
    assert tbconn.load(conn, settings)["password"] == "s3cret-pw"
    assert tbconn.version(conn) > v1
    eff = tbconn.effective_settings(conn, settings)
    assert (eff.tb_url, eff.tb_username, eff.tb_password, eff.tb_verify_tls) == ("http://tb.test", "reader2", "s3cret-pw", True)
    # 저장된 비밀번호를 다른 주소로 옮길 수 없음 (주소를 바꾸면 비밀번호 재입력)
    with pytest.raises(ValueError, match="주소를 바꾸면"):
        tbconn.save(conn, settings, url="https://evil.test", username="reader2", password="", verify_tls=True, by="a")
    assert tbconn.load(conn, settings)["url"] == "http://tb.test"
    # 인증서 검증을 끄는 것도 마찬가지 (켜는 건 비밀번호 없이 가능)
    with pytest.raises(ValueError, match="TLS"):
        tbconn.save(conn, settings, url="http://tb.test", username="reader2", password="", verify_tls=False, by="a")
    assert tbconn.load(conn, settings)["verify_tls"] is True
    tbconn.save(conn, settings, url="http://tb.test", username="reader2", password="s3cret-pw", verify_tls=False, by="a")
    tbconn.save(conn, settings, url="http://tb.test", username="reader2", password="", verify_tls=True, by="a")
    assert tbconn.load(conn, settings)["verify_tls"] is True
    tbconn.save(conn, settings, url="https://tb2.test", username="reader2", password="new-pw", verify_tls=True, by="a")
    assert tbconn.load(conn, settings)["password"] == "new-pw"


def test_env_settings_used_until_saved(conn, settings):
    c = tbconn.public(conn, settings)
    assert c["source"] == "env" and c["url"] == "http://tb.test" and c["password_set"] is True
    assert tbconn.version(conn) is None
    assert tbconn.effective_settings(conn, settings) is settings


def test_lost_key_file_requires_reentry(conn, settings):
    tbconn.save(conn, settings, url="http://tb.test", username="reader", password="pw", verify_tls=True, by="a")
    os.remove(tbconn.secret_key_path(settings))
    c = tbconn.load(conn, settings)
    assert c["password"] == "" and "다시 입력" in c["error"]
    with pytest.raises(ValueError, match="비밀번호"):   # 읽을 수 없는 비밀번호를 '유지'할 수는 없음
        tbconn.save(conn, settings, url="http://tb.test", username="reader", password=None, verify_tls=True, by="a")
    tbconn.save(conn, settings, url="http://tb.test", username="reader", password="pw", verify_tls=True, by="a")
    assert tbconn.load(conn, settings)["error"] is None


def test_worker_applies_new_connection_without_restart(conn, settings, tb, fleet):
    """잘못된 비밀번호 → 로그인 거부로 30분 대기 → 화면에서 고치면 다음 단계에서 바로 재시도·수집."""
    w = build_worker(conn, dataclasses.replace(settings, tb_password="wrong"), transport=tb.transport(),
                     sleep=lambda s: None)
    outcome = None
    for _ in range(5):   # 주기 생성 작업은 TB 요청 없이 끝나고, 그다음 작업에서 로그인 거부
        outcome = w.step()
        if outcome == "circuit_open":
            break
    assert outcome == "circuit_open" and w.client.limiter.circuit_open
    assert "로그인 거부" in conn.execute("SELECT last_error FROM scheduler_state").fetchone()[0]
    logins_before = len(tb.logins)

    tbconn.save(conn, settings, url="http://tb.test", username="reader-ui", password="pw", verify_tls=True, by="admin")
    w.run_until_idle()
    assert tb.logins[logins_before:][0] == "reader-ui"
    assert conn.execute("SELECT COUNT(*) FROM entity").fetchone()[0] == 6
    st = conn.execute("SELECT last_error, worker_config FROM scheduler_state").fetchone()
    assert st["last_error"] is None or "로그인 거부" not in st["last_error"]
    cfg = json.loads(st["worker_config"])
    assert cfg["tb_conn_version"] == tbconn.version(conn) and cfg["tb_username"] == "reader-ui"


def test_worker_waits_when_unconfigured(conn, settings, tb, fleet):
    settings = dataclasses.replace(settings, tb_username="", tb_password="")
    create_user(conn, "admin", "admin-pass-1", "ADMIN")
    api = TestClient(create_app(settings))
    h = _h(api, "admin", "admin-pass-1")
    assert api.get("/api/scheduler", headers=h).json()["tb_configured"] is False
    w = build_worker(conn, settings, transport=tb.transport(), sleep=lambda s: None)
    assert w.step() == "unconfigured"
    assert w.run_until_idle() == 0
    assert tb.requests == []
    assert "TB 연결 설정이 없습니다" in conn.execute("SELECT last_error FROM scheduler_state").fetchone()[0]
    tbconn.save(conn, settings, url="http://tb.test", username="reader", password="pw", verify_tls=True, by="admin")
    assert api.get("/api/scheduler", headers=h).json()["tb_configured"] is True
    w.run_until_idle()
    assert conn.execute("SELECT COUNT(*) FROM entity").fetchone()[0] == 6


@pytest.fixture
def api(settings, conn, tb, fleet):
    create_user(conn, "admin", "admin-pass-1", "ADMIN")
    create_user(conn, "analyst", "analyst-pass", "ANALYST")
    return TestClient(create_app(settings, tb_transport=tb.transport()))


def _h(api, user, pw):
    return {"Authorization": "Bearer " + api.post("/api/auth/login", json={"login": user, "password": pw}).json()["token"]}


def test_api_permissions_audit_and_apply_status(api, conn, settings, tb):
    an, ad = _h(api, "analyst", "analyst-pass"), _h(api, "admin", "admin-pass-1")
    body = {"url": "http://tb.test", "username": "reader-ui", "password": "pw", "verify_tls": True}
    got = api.get("/api/tb-connection", headers=an).json()
    assert got["source"] == "env" and "password" not in got
    assert api.get("/api/scheduler", headers=an).json()["tb_configured"] is True   # 환경변수 계정
    assert api.put("/api/tb-connection", headers=an, json=body).status_code == 403
    assert api.post("/api/tb-connection/test", headers=an, json=body).status_code == 403
    assert api.put("/api/tb-connection", headers=ad, json=body | {"url": "ftp://x"}).status_code == 400

    r = api.put("/api/tb-connection", headers=ad, json=body)
    assert r.status_code == 200 and r.json()["source"] == "ui" and "pw" not in r.text
    a = conn.execute("SELECT action, target, detail_json FROM audit_log WHERE action='TB_CONNECTION_UPDATE'").fetchone()
    detail = json.loads(a["detail_json"])
    assert a["target"] == "http://tb.test" and detail["password_changed"] is True
    assert "pw" not in detail.values() and "password" not in detail

    assert api.get("/api/tb-connection", headers=ad).json()["worker"]["applied"] is False
    w = build_worker(conn, settings, transport=tb.transport(), sleep=lambda s: None)
    w.step()
    got = api.get("/api/tb-connection", headers=ad).json()
    assert got["worker"]["applied"] is True and got["worker"]["username"] == "reader-ui"


def test_connection_test_endpoint(api, conn, tb):
    ad = _h(api, "admin", "admin-pass-1")
    ok = api.post("/api/tb-connection/test", headers=ad,
                  json={"url": "http://tb.test", "username": "reader", "password": "pw"}).json()
    assert ok["ok"] is True and ok["authority"] == "TENANT_ADMIN"
    n = len(tb.logins)
    bad = api.post("/api/tb-connection/test", headers=ad,
                   json={"url": "http://tb.test", "username": "reader", "password": "nope"}).json()
    assert bad["ok"] is False and "로그인 거부" in bad["message"]
    assert len(tb.logins) == n + 1                       # 잘못된 비밀번호로 재시도하지 않음
    # 비밀번호를 비우면 저장된(여기서는 환경변수) 비밀번호로 시험
    assert api.post("/api/tb-connection/test", headers=ad,
                    json={"url": "http://tb.test", "username": "reader"}).json()["ok"] is True
    # 저장된 비밀번호를 다른 주소로 보내지 않음 — 요청 자체를 보내지 않고 거부
    n = len(tb.logins)
    r = api.post("/api/tb-connection/test", headers=ad, json={"url": "https://attacker.test", "username": "reader"})
    assert r.status_code == 400 and "주소를 바꾸면" in r.json()["detail"]
    assert len(tb.logins) == n
    r = api.put("/api/tb-connection", headers=ad, json={"url": "https://attacker.test", "username": "reader"})
    assert r.status_code == 400
    r = api.post("/api/tb-connection/test", headers=ad, json={"url": "http://tb.test", "username": "reader", "verify_tls": False})
    assert r.status_code == 400 and "TLS" in r.json()["detail"]
    assert len(tb.logins) == n
    # 실패 메시지에 상대 서버의 응답 본문을 싣지 않음 (상태 코드만)
    tb.fail["/api/auth/login"] = [500]
    bad = api.post("/api/tb-connection/test", headers=ad,
                   json={"url": "http://tb.test", "username": "reader", "password": "pw"}).json()
    assert bad == {"ok": False, "message": "TB 연결 실패: HTTP 500"}
    assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action='TB_CONNECTION_TEST'").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM app_setting WHERE key='tb_connection'").fetchone()[0] == 0  # 시험은 저장 안 함
