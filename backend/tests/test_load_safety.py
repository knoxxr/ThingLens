"""TB 부하 안전장치: 요청 무게, 종류별 기준 지연, 로그인 거부, 시간 초과 재시도, 워커 중복 실행, 범위 점검의 캐시 사용."""

import httpx
import pytest

from thinglens.scheduler.worker import WorkerLockError, acquire_worker_lock, build_worker
from thinglens.sync import handlers
from thinglens.tb.client import AuthFailed, TbClient, TbError
from thinglens.tb.ratelimit import AdaptiveRateLimiter


class Clock:
    def __init__(self):
        self.t = 0.0
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def test_heavy_request_costs_more_budget():
    c = Clock()
    lim = AdaptiveRateLimiter(2.0, clock=c, sleep=c.sleep)
    lim.acquire(cost=1)
    lim.acquire(cost=4)          # 바로 직전 요청은 가벼움 → 0.5초 대기
    lim.acquire(cost=1)          # 직전 요청이 무거움(4) → 2초 대기
    assert c.slept == [0.5, 2.0]


def test_latency_baseline_is_per_category():
    lim = AdaptiveRateLimiter(2.0)
    for _ in range(10):
        lim.record(10, ok=True, category="attributes")
    for _ in range(10):                       # 큰 응답은 원래 느림 — 감속하면 안 됨
        lim.record(400, ok=True, category="samples")
    assert lim.rate == 2.0 and lim.baseline_ms == {"attributes": 10, "samples": 400}
    for _ in range(5):                        # 작은 요청이 평소보다 크게 느려짐 → TB 부하 신호
        lim.record(300, ok=True, category="attributes")
    assert lim.rate < 2.0


def test_rejected_login_is_not_retried_and_pauses_worker(conn, settings, tb, fleet):
    settings.tb_password = "wrong"
    w = build_worker(conn, settings, transport=tb.transport(), sleep=lambda s: None)
    outcomes = [w.step() for _ in range(3)]          # START_CYCLE(TB 요청 없음) → 첫 TB 요청 작업
    assert outcomes[-1] == "circuit_open" and "failed" not in outcomes
    logins = [r for r in tb.requests if r[1] == "/api/auth/login"]
    assert len(logins) == 1                                    # 같은 작업에서 다시 로그인하지 않음
    assert w.step() == "circuit_open" and len([r for r in tb.requests if r[1] == "/api/auth/login"]) == 1
    st = conn.execute("SELECT last_error FROM scheduler_state").fetchone()[0]
    assert "로그인 거부" in st
    assert conn.execute("SELECT COUNT(*) FROM sync_task WHERE status='FAILED'").fetchone()[0] == 0


def test_timeout_waits_at_least_timeout_before_retry():
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path == "/api/auth/login":
            return httpx.Response(200, json={"token": "t", "refreshToken": "r"})
        if len(calls) == 2:
            raise httpx.ReadTimeout("slow", request=req)
        return httpx.Response(200, json={"ok": 1})

    slept = []
    lim = AdaptiveRateLimiter(1000)
    c = TbClient("http://tb", "u", "p", lim, timeout=30, transport=httpx.MockTransport(handler), sleep=slept.append)
    assert c.get("/api/x") == {"ok": 1}
    assert slept and slept[0] >= 30          # TB 쪽 이전 조회가 끝날 시간을 줌 (겹쳐 실행 방지)


def test_auth_failed_is_tb_error():
    assert issubclass(AuthFailed, TbError)


def test_only_one_worker_per_db(tmp_path):
    db = str(tmp_path / "x.db")
    lock = acquire_worker_lock(db)
    with pytest.raises(WorkerLockError):
        acquire_worker_lock(db)
    lock.close()
    acquire_worker_lock(db).close()           # 해제 후에는 다시 가능


def test_range_checks_use_local_cache(conn, worker, tb, fleet):
    worker.run_until_idle()
    assert conn.execute("SELECT COUNT(*) FROM ts_watermark WHERE entity_id=?", (fleet["ts_a1"],)).fetchone()[0] == 2
    tb.agg_requests.clear()
    handlers.quality_check(worker.ctx, {"entity_id": fleet["ts_a1"]})
    assert tb.agg_requests == []              # 캐시가 덮는 키는 TB 집계 요청 없음
    env = {r["key"]: r for r in conn.execute("SELECT * FROM key_envelope WHERE entity_id=? AND kind='daily'",
                                             (fleet["ts_a1"],))}
    t = env["temperature"]
    assert t["count"] > 1000 and t["min"] < t["max"]          # 24시간 1분 값 약 1,440개
    wm = conn.execute("SELECT last_ms FROM ts_watermark WHERE entity_id=? AND key='temperature'",
                      (fleet["ts_a1"],)).fetchone()[0]
    assert t["end_ts"] == wm
