"""설정. 모든 값은 환경변수로 덮어쓸 수 있다 (THINGLENS_*, TB_*)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

# 시간대별 수집 예산 (계획서 §3.3 ①). 먼저 일치하는 창이 적용되고, 없으면 default_factor.
DEFAULT_RATE_WINDOWS = [
    {"name": "야간", "days": "mon-sun", "start": "01:00", "end": "06:00", "factor": 1.0},
    {"name": "업무시간", "days": "mon-fri", "start": "08:00", "end": "19:00", "factor": 0.2},
]


def _env(name, default=None, cast=str):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return cast(v)


def _bool(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    db_path: str = "data/thinglens.db"
    timezone: str = "Asia/Seoul"

    # ThingsBoard 접속 (읽기 전용 계정)
    tb_url: str = "http://localhost:8080"
    tb_username: str = ""
    tb_password: str = ""
    tb_verify_tls: bool = True
    tb_ca_bundle: str | None = None
    tb_timeout_s: float = 30.0
    secret_key_file: str | None = None    # 화면에서 입력한 TB 비밀번호 암호화 키 (기본: DB 디렉터리/thinglens.secret.key)

    # 저부하 수집 (계획서 §3.3, §3.5)
    rate_max: float = 2.0                 # req/s 상한 (시간대 계수 곱하기 전)
    rate_min: float = 0.1
    points_per_token: int = 10_000        # 원시값 이만큼을 읽는 요청 = 가벼운 요청 1건 분량 (요청 무게 반영)
    auth_hold_min: float = 30.0           # TB 로그인 거부 시 이 시간 동안 시도 중단 (계정 잠김 방지)
    rate_windows: list = field(default_factory=lambda: list(DEFAULT_RATE_WINDOWS))
    rate_default_factor: float = 0.5
    page_size: int = 100
    max_points_per_request: int = 50_000
    sample_points: int = 60

    # 주기
    meta_sync_interval_h: float = 6.0     # 엔티티 목록 동기화 주기
    detail_sync_interval_h: float = 24.0  # 엔티티 상세(관계·속성·키) 재확인 주기
    profile_interval_d: float = 7.0       # 키 분석(샘플 3개 창 + 7일 범위) 재수행 주기
    quality_interval_h: float = 24.0      # 품질 점검(최근 샘플 + 24시간 범위) 주기
    request_log_retention_d: float = 7.0

    # 시계열 수집·상관 분석 (Phase 5)
    ts_root: str = "data/ts"
    backfill_days_high: float = 7.0       # 고빈도(<10초) 키 초기 백필
    backfill_days_other: float = 30.0     # 나머지 키 초기 백필
    raw_retention_h: float = 48.0         # 고빈도 키 원시값 보존 (지연 상관용), 0 이면 저장 안 함
    ts_sync_interval_h: float = 6.0       # 증분 수집 주기
    ts_requests_per_task: int = 40        # 작업 1개가 TB에 보내는 최대 요청 수 (넘으면 다음 작업으로 이어감)
    corr_baseline_days: float = 14.0      # 상관 기준선 기간
    corr_current_hours: float = 24.0      # 비교할 최근 기간
    corr_baseline_min: float = 0.7        # 기준선 상관이 이 이상인 쌍만 감시
    corr_drop: float = 0.4                # 기준선 대비 이만큼 떨어지면 '상관 깨짐'

    # 관계 구조 분석 (Phase 3)
    hierarchy_relations: list = field(default_factory=lambda: ["Contains"])
    max_hierarchy_depth: int = 6

    # 앱 로그인
    session_ttl_h: float = 12.0

    # 웹 화면 (빌드 결과 디렉터리). 없으면 API만 제공
    web_dir: str | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        s = cls()
        s.db_path = _env("THINGLENS_DB", s.db_path)
        s.timezone = _env("THINGLENS_TZ", s.timezone)
        s.tb_url = _env("TB_URL", s.tb_url)
        s.tb_username = _env("TB_USERNAME", s.tb_username)
        s.tb_password = _env("TB_PASSWORD", s.tb_password)
        s.tb_verify_tls = _env("TB_VERIFY_TLS", s.tb_verify_tls, _bool)
        s.tb_ca_bundle = _env("TB_CA_BUNDLE", s.tb_ca_bundle)
        s.tb_timeout_s = _env("TB_TIMEOUT_S", s.tb_timeout_s, float)
        s.secret_key_file = _env("THINGLENS_SECRET_KEY_FILE", s.secret_key_file)
        s.rate_max = _env("THINGLENS_RATE_MAX", s.rate_max, float)
        s.rate_default_factor = _env("THINGLENS_RATE_DEFAULT_FACTOR", s.rate_default_factor, float)
        s.points_per_token = _env("THINGLENS_POINTS_PER_TOKEN", s.points_per_token, int)
        s.auth_hold_min = _env("THINGLENS_AUTH_HOLD_MIN", s.auth_hold_min, float)
        windows = _env("THINGLENS_RATE_WINDOWS")
        if windows:
            s.rate_windows = json.loads(windows)
        s.max_points_per_request = _env("THINGLENS_MAX_POINTS_PER_REQUEST", s.max_points_per_request, int)
        s.sample_points = _env("THINGLENS_SAMPLE_POINTS", s.sample_points, int)
        s.meta_sync_interval_h = _env("THINGLENS_META_SYNC_INTERVAL_H", s.meta_sync_interval_h, float)
        s.detail_sync_interval_h = _env("THINGLENS_DETAIL_SYNC_INTERVAL_H", s.detail_sync_interval_h, float)
        s.profile_interval_d = _env("THINGLENS_PROFILE_INTERVAL_D", s.profile_interval_d, float)
        s.quality_interval_h = _env("THINGLENS_QUALITY_INTERVAL_H", s.quality_interval_h, float)
        s.session_ttl_h = _env("THINGLENS_SESSION_TTL_H", s.session_ttl_h, float)
        s.web_dir = _env("THINGLENS_WEB_DIR", s.web_dir)
        s.ts_root = _env("THINGLENS_TS_ROOT", s.ts_root)
        s.backfill_days_high = _env("THINGLENS_BACKFILL_DAYS_HIGH", s.backfill_days_high, float)
        s.backfill_days_other = _env("THINGLENS_BACKFILL_DAYS_OTHER", s.backfill_days_other, float)
        s.raw_retention_h = _env("THINGLENS_RAW_RETENTION_H", s.raw_retention_h, float)
        s.ts_sync_interval_h = _env("THINGLENS_TS_SYNC_INTERVAL_H", s.ts_sync_interval_h, float)
        s.ts_requests_per_task = _env("THINGLENS_TS_REQUESTS_PER_TASK", s.ts_requests_per_task, int)
        s.corr_baseline_days = _env("THINGLENS_CORR_BASELINE_DAYS", s.corr_baseline_days, float)
        s.corr_current_hours = _env("THINGLENS_CORR_CURRENT_HOURS", s.corr_current_hours, float)
        rels = _env("THINGLENS_HIERARCHY_RELATIONS")
        if rels:
            s.hierarchy_relations = [r.strip() for r in rels.split(",") if r.strip()]
        s.max_hierarchy_depth = _env("THINGLENS_MAX_HIERARCHY_DEPTH", s.max_hierarchy_depth, int)
        return s
