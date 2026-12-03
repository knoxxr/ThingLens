"""ThingsBoard 연결 설정 (화면에서 입력·변경).

- 저장: app_setting 'tb_connection' = {url, username, password_enc, verify_tls}. 화면 설정이 있으면 환경변수
  (TB_URL·TB_USERNAME·TB_PASSWORD·TB_VERIFY_TLS)보다 우선한다. 없으면 환경변수를 그대로 쓴다.
- 비밀번호는 Fernet(AES-128-CBC + HMAC)으로 암호화해 저장하고, 키는 DB 옆 키 파일(권한 600)에 둔다.
  API 서버와 수집 워커가 같은 키 파일을 읽어야 하므로 기본 위치는 DB 디렉터리.
  DB 파일만 유출돼서는 비밀번호를 알 수 없다 — 키 파일을 DB와 함께 백업·복사하지 않도록 주의.
- 비밀번호는 API 응답으로 절대 내보내지 않는다 (설정 여부만).
"""

from __future__ import annotations

import dataclasses
import json
import os
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken

from .config import Settings
from .db import loads, now_ms

SETTING_KEY = "tb_connection"


class SecretKeyError(RuntimeError):
    pass


def secret_key_path(settings: Settings) -> str:
    if settings.secret_key_file:
        return settings.secret_key_file
    return os.path.join(os.path.dirname(os.path.abspath(settings.db_path)), "thinglens.secret.key")


def _fernet(settings: Settings, create: bool) -> Fernet:
    path = secret_key_path(settings)
    if not os.path.exists(path):
        if not create:
            raise SecretKeyError(f"암호화 키 파일이 없습니다 ({path})")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:  # 두 프로세스가 동시에 만들어도 하나만 이긴다 (O_EXCL)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
        except FileExistsError:
            pass
    with open(path, "rb") as f:
        key = f.read().strip()
    try:
        return Fernet(key)
    except ValueError as e:
        raise SecretKeyError(f"암호화 키 파일 형식이 잘못되었습니다 ({path})") from e


def validate_url(url: str) -> str:
    url = url.strip().rstrip("/")
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ValueError("TB 주소는 http:// 또는 https:// 로 시작해야 합니다 (예: https://tb.example.com)")
    return url


def reuse_blocked(stored_url: str | None, stored_verify_tls: bool, url: str, verify_tls: bool) -> str | None:
    """저장된 비밀번호를 (다시 입력받지 않고) 이 연결에 써도 되는지. 안 되면 사유.
    저장된 비밀번호는 저장된 주소로, 저장 당시보다 약하지 않은 TLS 로만 보낸다 — 관리자 화면에서
    주소를 바꾸거나 인증서 검증을 꺼서 비밀번호를 다른 서버·가로채는 쪽으로 보내는 것을 막는다."""
    if not stored_url or url != validate_url(stored_url):
        return "주소를 바꾸면 TB 비밀번호를 다시 입력해야 합니다"
    if stored_verify_tls and not verify_tls:
        return "TLS 인증서 검증을 끄려면 TB 비밀번호를 다시 입력해야 합니다"
    return None


def _row(conn):
    return conn.execute("SELECT value_json, updated_by, updated_ms FROM app_setting WHERE key=?",
                        (SETTING_KEY,)).fetchone()


def version(conn) -> int | None:
    """설정이 바뀌었는지 워커가 매 단계 확인하는 값 (저장 시각). 화면 설정이 없으면 None."""
    r = _row(conn)
    return r["updated_ms"] if r else None


def load(conn, settings: Settings) -> dict:
    """실제로 쓸 연결 설정. password 는 복호화한 평문 (내부용 — API 응답에 넣지 말 것)."""
    r = _row(conn)
    if r is None:
        return {"source": "env", "url": settings.tb_url, "username": settings.tb_username,
                "password": settings.tb_password, "verify_tls": settings.tb_verify_tls,
                "updated_by": None, "updated_ms": None, "error": None}
    v = loads(r["value_json"])
    password, error = "", None
    if v.get("password_enc"):
        try:
            password = _fernet(settings, create=False).decrypt(v["password_enc"].encode()).decode()
        except (SecretKeyError, InvalidToken) as e:
            # 키 파일이 없거나 바뀜 (다른 서버로 DB만 옮긴 경우 등) → 비밀번호를 다시 입력해야 함
            error = f"저장된 TB 비밀번호를 읽을 수 없습니다 — 다시 입력하세요 ({e or '키가 다름'})"
    return {"source": "ui", "url": v["url"], "username": v["username"], "password": password,
            "verify_tls": bool(v.get("verify_tls", True)), "updated_by": r["updated_by"],
            "updated_ms": r["updated_ms"], "error": error}


def public(conn, settings: Settings) -> dict:
    """API 응답용: 비밀번호는 설정 여부만."""
    c = load(conn, settings)
    pw = c.pop("password")
    return c | {"password_set": bool(pw)}


def save(conn, settings: Settings, *, url: str, username: str, password: str | None, verify_tls: bool,
         by: str) -> dict:
    """password=None 이면 저장된 비밀번호 유지. 저장된 비밀번호가 없는데 None 이면 ValueError."""
    url = validate_url(url)
    username = username.strip()
    if not username:
        raise ValueError("TB 계정을 입력하세요")
    r = _row(conn)
    old = loads(r["value_json"]) if r else {}
    if password:
        enc = _fernet(settings, create=True).encrypt(password.encode()).decode()
    elif old.get("password_enc") and (blocked := reuse_blocked(old.get("url"), old.get("verify_tls", True),
                                                               url, verify_tls)):
        raise ValueError(blocked)
    elif old.get("password_enc") and not load(conn, settings)["error"]:
        enc = old["password_enc"]
    else:
        raise ValueError("TB 비밀번호를 입력하세요")
    val = {"url": url, "username": username, "password_enc": enc, "verify_tls": bool(verify_tls)}
    ts = now_ms()
    if r is not None and r["updated_ms"] is not None and ts <= r["updated_ms"]:
        ts = r["updated_ms"] + 1  # 같은 밀리초에 두 번 저장해도 워커가 변경을 알아차리게
    conn.execute("INSERT INTO app_setting (key, value_json, updated_by, updated_ms) VALUES (?, ?, ?, ?)"
                 " ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_by=excluded.updated_by,"
                 " updated_ms=excluded.updated_ms", (SETTING_KEY, json.dumps(val), by, ts))
    return public(conn, settings)


def effective_settings(conn, settings: Settings) -> Settings:
    """환경변수 설정에 화면 설정을 덮어쓴 사본."""
    c = load(conn, settings)
    if c["source"] == "env":
        return settings
    return dataclasses.replace(settings, tb_url=c["url"], tb_username=c["username"], tb_password=c["password"],
                               tb_verify_tls=c["verify_tls"])
