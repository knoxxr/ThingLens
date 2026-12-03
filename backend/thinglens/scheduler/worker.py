"""백그라운드 수집 워커 (별도 프로세스: `thinglens scheduler`).

한 번에 하나의 작업만 순서대로 처리한다 (동시 요청 1). 매 단계마다
  1) 시간대 예산으로 속도 상한 조정  2) 일시정지·서킷 확인  3) 주기 도래 시 동기화 주기 생성
  4) 우선순위가 가장 높은 작업 1개 실행
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import tbconn
from ..config import Settings
from ..db import dumps, now_ms
from ..sync.handlers import HANDLERS, Ctx
from ..tb.adapter import TbAdapter
from ..tb.client import AuthFailed, CircuitOpen, TbClient, TbError
from . import queue as q
from .budget import window_for

log = logging.getLogger("thinglens.scheduler")


class Worker:
    def __init__(self, conn, client: TbClient, settings: Settings, *, clock=None, make_client=None,
                 base_settings: Settings | None = None, conn_version: int | None = None):
        """make_client(settings, limiter) 를 주면 화면에서 TB 연결 설정이 바뀔 때 클라이언트를 다시 만든다.
        base_settings: 환경변수 설정 (화면 설정을 덮어쓰기 전), conn_version: 시작 시 적용한 화면 설정 버전."""
        self.conn = conn
        self._make_client = make_client
        self.base_settings = base_settings or settings
        self._conn_version = conn_version
        self._auth_held_task: int | None = None
        self._clock = clock or (lambda: datetime.now(ZoneInfo(settings.timezone)))
        self._last_housekeeping = 0
        self._use_client(client, settings)
        q.reset_running(conn)  # 비정상 종료 후 재시작 → 이어서 수행
        self._write_config()

    def _use_client(self, client: TbClient, settings: Settings) -> None:
        self.client = client
        self.settings = settings
        self.ctx = Ctx(self.conn, TbAdapter(client, settings.page_size, settings.points_per_token), settings)
        client._on_request = self._log_request

    def _write_config(self) -> None:
        s = self.settings
        self.conn.execute("UPDATE scheduler_state SET worker_config=? WHERE id=1", (dumps({
            "rate_max": s.rate_max, "rate_windows": s.rate_windows,
            "rate_default_factor": s.rate_default_factor, "timezone": s.timezone,
            "meta_sync_interval_h": s.meta_sync_interval_h,
            "detail_sync_interval_h": s.detail_sync_interval_h,
            "profile_interval_d": s.profile_interval_d, "tb_url": s.tb_url, "tb_username": s.tb_username,
            "tb_conn_version": self._conn_version}),))

    # -- TB 연결 설정 변경 (화면) ------------------------------------------------
    def _check_connection(self) -> None:
        if self._make_client is None:
            return
        v = tbconn.version(self.conn)
        if v == self._conn_version:
            return
        new = tbconn.effective_settings(self.conn, self.base_settings)
        old = self.client
        limiter = old.limiter
        limiter.open_until = 0.0  # 이전 연결의 로그인 거부 대기·서킷은 새 설정에 적용하지 않음
        self._use_client(self._make_client(new, limiter), new)
        old.close()
        self._conn_version = v
        if self._auth_held_task is not None:  # 로그인 거부로 미뤄 둔 작업을 바로 다시 시도
            self.conn.execute("UPDATE sync_task SET next_run_ms=? WHERE id=? AND status='PENDING'",
                              (now_ms(), self._auth_held_task))
            self._auth_held_task = None
        self.conn.execute("UPDATE scheduler_state SET last_error=NULL WHERE id=1")
        self._write_config()
        log.info("TB 연결 설정 변경 적용: %s (%s)", new.tb_url, new.tb_username)

    # -- 요청 로그 ------------------------------------------------------------
    def _log_request(self, category, latency_ms, status):
        self.conn.execute("INSERT INTO tb_request_log (ts_ms, category, latency_ms, status) VALUES (?, ?, ?, ?)",
                          (now_ms(), category, latency_ms, status))

    # -- 상태 ----------------------------------------------------------------
    def _state(self):
        return self.conn.execute("SELECT * FROM scheduler_state WHERE id=1").fetchone()

    def _apply_budget(self) -> str:
        name, factor = window_for(self._clock(), self.settings.rate_windows, self.settings.rate_default_factor)
        self.client.limiter.set_ceiling(self.settings.rate_max * factor)
        return name

    def _heartbeat(self, window_name: str, error: str | None = None):
        lim = self.client.limiter
        open_until = now_ms() + int(lim.seconds_until_closed() * 1000) if lim.circuit_open else None
        self.conn.execute(
            "UPDATE scheduler_state SET current_rate=?, window_name=?, circuit_open_until_ms=?, last_heartbeat_ms=?,"
            " last_error=COALESCE(?, last_error) WHERE id=1",
            (round(lim.rate, 3), window_name, open_until, now_ms(), error))

    def maybe_schedule_cycle(self) -> bool:
        running = self.conn.execute("SELECT 1 FROM sync_cycle WHERE status='RUNNING' LIMIT 1").fetchone()
        if running:
            return False
        last = self.conn.execute("SELECT MAX(started_ms) FROM sync_cycle").fetchone()[0]
        due = last is None or now_ms() - last >= self.settings.meta_sync_interval_h * 3_600_000
        if due:
            return q.enqueue(self.conn, "START_CYCLE", {}, q.PRIO_CYCLE, "cycle") is not None
        return False

    def _housekeeping(self):
        if now_ms() - self._last_housekeeping < 3_600_000:
            return
        self._last_housekeeping = now_ms()
        cutoff = now_ms() - int(self.settings.request_log_retention_d * 86_400_000)
        self.conn.execute("DELETE FROM tb_request_log WHERE ts_ms < ?", (cutoff,))
        self.conn.execute("DELETE FROM session WHERE expires_ms < ?", (now_ms(),))
        q.purge_done(self.conn, now_ms() - 7 * 86_400_000)

    # -- 한 단계 -------------------------------------------------------------
    def step(self) -> str:
        self._check_connection()
        window = self._apply_budget()
        self._housekeeping()
        if not (self.settings.tb_username and self.settings.tb_password):
            c = tbconn.load(self.conn, self.base_settings)
            self._heartbeat(window, c["error"] or "TB 연결 설정이 없습니다 — 수집 상태 화면에서 TB 주소·계정을 입력하세요")
            return "unconfigured"
        if self._state()["paused"]:
            self._heartbeat(window)
            return "paused"
        if self.client.limiter.circuit_open:
            self._heartbeat(window)
            return "circuit_open"
        self.maybe_schedule_cycle()
        row = q.claim_next(self.conn)
        if row is None:
            self._heartbeat(window)
            return "idle"
        kind, payload = row["kind"], q.payload(row)
        try:
            result = HANDLERS[kind](self.ctx, payload)
            if result == "WAIT":
                q.release(self.conn, row["id"], 30_000)
            else:
                q.complete(self.conn, row["id"])
            self._heartbeat(window)
            return kind
        except AuthFailed as e:
            # 같은 계정으로 계속 시도하면 TB가 계정을 잠글 수 있다 → 일정 시간 TB 요청을 모두 멈춤
            hold = self.settings.auth_hold_min * 60
            self.client.limiter.open_until = self.client.limiter._clock() + hold
            q.release(self.conn, row["id"], int(hold * 1000) + 1000)
            self._auth_held_task = row["id"]
            log.error("TB 로그인 거부 — %.0f분 동안 요청 중단: %s", hold / 60, e)
            self._heartbeat(window, f"TB 로그인 거부 — 계정·비밀번호 확인 필요 ({hold / 60:.0f}분 후 재시도)")
            return "circuit_open"
        except CircuitOpen as e:
            q.release(self.conn, row["id"], int(e.seconds * 1000) + 1000)
            self._heartbeat(window, str(e))
            return "circuit_open"
        except (TbError, Exception) as e:  # noqa: BLE001 — 작업 단위로 격리
            outcome = q.fail(self.conn, row["id"], f"{type(e).__name__}: {e}")
            log.warning("작업 실패 %s %s → %s: %s", kind, payload, outcome, e)
            self._heartbeat(window, f"{kind}: {e}")
            return "failed"

    def run_forever(self, stop: threading.Event | None = None, idle_sleep: float = 2.0) -> None:
        stop = stop or threading.Event()
        log.info("스케줄러 시작 (상한 %.2f req/s)", self.settings.rate_max)
        while not stop.is_set():
            outcome = self.step()
            if outcome in ("idle", "paused", "circuit_open", "unconfigured"):
                stop.wait(idle_sleep if outcome != "paused" else 5.0)

    def run_until_idle(self, max_steps: int = 100_000) -> int:
        """테스트·수동 실행용: 처리할 작업이 없을 때까지 실행. 실행한 작업 수 반환."""
        n = 0
        for _ in range(max_steps):
            outcome = self.step()
            if outcome in ("idle", "paused", "circuit_open", "unconfigured"):
                # FINISH_CYCLE 이 WAIT 으로 미뤄진 경우 등 — 대기 작업이 있으면 바로 당겨서 계속
                pending = self.conn.execute(
                    "SELECT MIN(next_run_ms) FROM sync_task WHERE status='PENDING'").fetchone()[0]
                if pending is None or outcome != "idle":
                    return n
                self.conn.execute("UPDATE sync_task SET next_run_ms=? WHERE status='PENDING'", (now_ms(),))
                continue
            n += 1
        return n


class WorkerLockError(RuntimeError):
    pass


def acquire_worker_lock(db_path: str):
    """수집 워커는 DB당 하나만. 둘이 돌면 속도 제한이 각자 적용돼 TB 요청이 두 배가 되고,
    시작할 때 '실행 중' 작업을 되돌리는 처리 때문에 같은 작업이 겹쳐 실행된다. 반환한 파일을 닫으면 해제
    (프로세스가 죽어도 OS가 해제). Linux·macOS는 flock, Windows는 첫 바이트 잠금(msvcrt)."""
    f = open(f"{db_path}.worker.lock", "a+")
    try:
        if sys.platform == "win32":
            import msvcrt
            # Windows는 죽은 프로세스의 잠금을 비동기로 푼다(실측 ~20ms) — 비정상 종료 직후 재시작이
            # '이미 실행 중'으로 거부되지 않게 잠깐 다시 시도
            deadline = time.monotonic() + 2.0
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise WorkerLockError(f"다른 수집 워커가 이미 실행 중입니다 ({db_path}). "
                              "scheduler 와 sync-once 는 동시에 실행할 수 없습니다.")
    return f


def tls_verify(settings: Settings) -> bool | str:
    """TLS 검증 끔이 우선, 켜져 있으면 사내 CA 묶음(있으면) 또는 기본 인증서."""
    return (settings.tb_ca_bundle or True) if settings.tb_verify_tls else False


def build_worker(conn, settings: Settings, transport=None, sleep=time.sleep) -> Worker:
    """settings: 환경변수 설정. 화면에서 저장한 TB 연결 설정이 있으면 그것을 덮어써 쓰고, 바뀌면 다시 읽는다."""
    from ..tb.ratelimit import AdaptiveRateLimiter

    def make_client(s: Settings, limiter) -> TbClient:
        return TbClient(s.tb_url, s.tb_username, s.tb_password, limiter,
                        timeout=s.tb_timeout_s, verify=tls_verify(s), transport=transport, sleep=sleep)

    version = tbconn.version(conn)
    effective = tbconn.effective_settings(conn, settings)
    limiter = AdaptiveRateLimiter(settings.rate_max, settings.rate_min, sleep=sleep)
    return Worker(conn, make_client(effective, limiter), effective, make_client=make_client,
                  base_settings=settings, conn_version=version)
