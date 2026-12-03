"""REST API (Phase 1): 로그인, 스케줄러 상태·제어, 엔티티·변경 이력 조회 (고객 범위 적용)."""


import json
import os
import statistics
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..auth import users
from ..config import Settings
from ..db import connect, loads, now_ms
from ..quality.checks import CHECK_KO
from ..scheduler import queue as q
from ..semantics.dictionary import ATTRIBUTE_ROLES, SEMANTICS
from ..semantics.infer import DATA_TYPE_KO
from ..sync.analysis import analyze_entity
from .. import consistency as cons
from .. import corr_service as cs
from ..tsstore import TsStore
from .. import tbconn
from .. import topology as topo_mod
from ..semantics.dictionary import TB_DYNAMIC_ATTRIBUTES


class LoginReq(BaseModel):
    login: str
    password: str


class RuleReq(BaseModel):
    profile: str | None = None      # None = 모든 프로파일의 같은 키 이름
    key: str
    semantic: str                   # SEMANTICS 의 id 또는 'unknown'(의미 없음 확정)
    unit: str | None = None


class RulesReq(BaseModel):
    inherit_keys: list[str]
    coverage_threshold: float
    coverage_min_entities: int
    coord_max_km: float
    inactive_days: float


class CorrReq(BaseModel):
    series: list[str] | None = None        # 'entity_id:key' 목록
    asset_id: str | None = None            # 또는 에셋 하위 전체
    semantics: list[str] | None = None     # 의미로 거르기 (예: ['temperature'])
    hours: float = 168
    resolution: str = "10m"
    method: str = "pearson"
    difference: bool = False
    remove_daily: bool = False


class PairReq(BaseModel):
    a: str
    b: str
    hours: float = 168
    resolution: str = "10m"
    difference: bool = False
    remove_daily: bool = False


class NamingDecisionReq(BaseModel):
    id: str
    status: str                     # ACCEPTED | DISMISSED | PROPOSED(결정 취소)
    proposed_key: str | None = None
    proposed_unit: str | None = None


class TbConnReq(BaseModel):
    url: str
    username: str
    password: str | None = None     # 비우면 저장된 비밀번호 유지
    verify_tls: bool = True


class UserCreateReq(BaseModel):
    login: str
    password: str
    role: str
    customer_ids: list[str] = []


def create_app(settings: Settings | None = None, tb_transport=None) -> FastAPI:
    """tb_transport: 'TB 연결 시험'에 쓸 httpx 전송 (테스트에서 가짜 TB 주입)."""
    settings = settings or Settings.from_env()
    app = FastAPI(title="ThingLens", version="0.1.0")

    def db():
        conn = connect(settings.db_path)
        try:
            yield conn
        finally:
            conn.close()

    Db = Annotated[object, Depends(db)]

    def current_user(conn: Db, authorization: Annotated[str | None, Header()] = None):
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "로그인이 필요합니다")
        u = users.user_for_token(conn, authorization[7:])
        if u is None:
            raise HTTPException(401, "세션이 만료되었습니다")
        return u

    User = Annotated[object, Depends(current_user)]

    def require(user, *roles):
        if user["role"] not in roles:
            raise HTTPException(403, "권한이 없습니다")

    def scope_sql(conn, user, alias="e"):
        scope = users.customer_scope(conn, user)
        if scope is None:
            return "1=1", []
        if not scope:
            return "0=1", []
        return f"{alias}.owner_id IN ({','.join('?' * len(scope))})", sorted(scope)

    # -- 인증 ---------------------------------------------------------------
    @app.post("/api/auth/login")
    def login(req: LoginReq, conn: Db):
        token = users.login(conn, req.login, req.password, settings.session_ttl_h)
        if token is None:
            raise HTTPException(401, "아이디 또는 비밀번호가 올바르지 않습니다")
        u = conn.execute("SELECT * FROM app_user WHERE login=?", (req.login,)).fetchone()
        return {"token": token, "user": _user_out(u)}

    @app.post("/api/auth/logout")
    def logout(conn: Db, user: User, authorization: Annotated[str, Header()]):
        users.logout(conn, authorization[7:])
        return {"ok": True}

    @app.get("/api/me")
    def me(user: User):
        return _user_out(user)

    # -- 사용자 관리 (ADMIN) ------------------------------------------------------
    @app.get("/api/users")
    def list_users(conn: Db, user: User):
        require(user, "ADMIN")
        return [_user_out(u) for u in conn.execute("SELECT * FROM app_user ORDER BY id")]

    @app.post("/api/users")
    def add_user(req: UserCreateReq, conn: Db, user: User):
        require(user, "ADMIN")
        try:
            uid = users.create_user(conn, req.login, req.password, req.role, req.customer_ids)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception:
            raise HTTPException(409, "이미 존재하는 아이디입니다")
        users.audit(conn, user["id"], user["login"], "USER_CREATE", req.login,
                    {"role": req.role, "customer_ids": req.customer_ids})
        return _user_out(conn.execute("SELECT * FROM app_user WHERE id=?", (uid,)).fetchone())

    @app.get("/api/audit")
    def audit_log(conn: Db, user: User, limit: int = Query(100, le=1000)):
        require(user, "ADMIN")
        rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r, detail=loads(r["detail_json"])) for r in rows]

    # -- 스케줄러 -----------------------------------------------------------------
    @app.get("/api/scheduler")
    def scheduler_status(conn: Db, user: User):
        require(user, "ADMIN", "ANALYST")
        st = dict(conn.execute("SELECT * FROM scheduler_state WHERE id=1").fetchone())
        hb = st.get("last_heartbeat_ms")
        st["worker_alive"] = bool(hb and now_ms() - hb < 60_000)
        since = now_ms() - 15 * 60_000
        reqs = conn.execute("SELECT latency_ms, status FROM tb_request_log WHERE ts_ms >= ?", (since,)).fetchall()
        lat = sorted(r["latency_ms"] for r in reqs)
        st["requests_15m"] = {
            "count": len(reqs),
            "per_sec": round(len(reqs) / 900, 3),
            "p50_ms": round(statistics.median(lat)) if lat else None,
            "p95_ms": round(lat[max(0, int(len(lat) * 0.95) - 1)]) if lat else None,
            "load_errors": sum(1 for r in reqs if r["status"] is None or r["status"] == 429 or r["status"] >= 500),
        }
        st["queue"] = q.counts(conn)
        st["pending"] = q.pending_count(conn)
        st["cycles"] = [dict(r) for r in conn.execute("SELECT * FROM sync_cycle ORDER BY id DESC LIMIT 5")]
        cfg = loads(st.pop("worker_config", None)) or {}   # 워커가 실제 적용 중인 설정
        st["worker_config"] = cfg
        st["ts_store"] = TsStore(settings.ts_root).coverage()
        st["ts_backlog"] = conn.execute(
            "SELECT COUNT(*) FROM entity WHERE deleted_ms IS NULL AND profile_synced_ms IS NOT NULL"
            " AND ts_synced_ms IS NULL").fetchone()[0]
        st["rate_max"] = cfg.get("rate_max")
        st["rate_windows"] = cfg.get("rate_windows", [])
        tc = tbconn.load(conn, settings)
        st["tb_configured"] = bool(tc["username"] and tc["password"] and not tc["error"])
        return st

    def _set_paused(conn, user, paused: bool):
        conn.execute("UPDATE scheduler_state SET paused=?, paused_by=?, paused_ms=? WHERE id=1",
                     (int(paused), user["login"] if paused else None, now_ms() if paused else None))
        users.audit(conn, user["id"], user["login"], "SCHEDULER_PAUSE" if paused else "SCHEDULER_RESUME")

    @app.post("/api/scheduler/pause")
    def pause(conn: Db, user: User):
        require(user, "ADMIN")
        _set_paused(conn, user, True)
        return {"paused": True}

    @app.post("/api/scheduler/resume")
    def resume(conn: Db, user: User):
        require(user, "ADMIN")
        _set_paused(conn, user, False)
        return {"paused": False}

    @app.post("/api/scheduler/sync-now")
    def sync_now(conn: Db, user: User, full: bool = True):
        """full=True(기본): 관계·속성·키까지 모든 엔티티를 즉시 재확인."""
        require(user, "ADMIN")
        if conn.execute("SELECT 1 FROM sync_cycle WHERE status='RUNNING'").fetchone():
            raise HTTPException(409, "이미 동기화 주기가 진행 중입니다")
        tid = q.enqueue(conn, "START_CYCLE", {"full": full}, q.PRIO_CYCLE, "cycle")
        users.audit(conn, user["id"], user["login"], "SYNC_NOW", detail={"full": full})
        return {"queued": tid is not None}

    # -- ThingsBoard 연결 설정 -----------------------------------------------------
    @app.get("/api/tb-connection")
    def tb_connection(conn: Db, user: User):
        """현재 연결 설정 (비밀번호는 설정 여부만), 워커 적용 여부."""
        require(user, "ADMIN", "ANALYST")
        c = tbconn.public(conn, settings)
        st = conn.execute("SELECT worker_config, last_heartbeat_ms FROM scheduler_state WHERE id=1").fetchone()
        cfg = loads(st["worker_config"]) or {}
        hb = st["last_heartbeat_ms"]
        c["worker"] = {"alive": bool(hb and now_ms() - hb < 60_000), "url": cfg.get("tb_url"),
                       "username": cfg.get("tb_username"),
                       "applied": "tb_conn_version" in cfg and cfg["tb_conn_version"] == tbconn.version(conn)}
        c["has_data"] = conn.execute("SELECT 1 FROM entity LIMIT 1").fetchone() is not None
        return c

    @app.put("/api/tb-connection")
    def put_tb_connection(req: TbConnReq, conn: Db, user: User):
        require(user, "ADMIN")
        before = tbconn.public(conn, settings)
        try:
            out = tbconn.save(conn, settings, url=req.url, username=req.username, password=req.password or None,
                              verify_tls=req.verify_tls, by=user["login"])
        except ValueError as e:
            raise HTTPException(400, str(e))
        except tbconn.SecretKeyError as e:
            raise HTTPException(500, str(e))
        users.audit(conn, user["id"], user["login"], "TB_CONNECTION_UPDATE", out["url"], {
            "url": out["url"], "username": out["username"], "verify_tls": out["verify_tls"],
            "password_changed": bool(req.password), "previous_url": before["url"], "previous_source": before["source"]})
        return out

    @app.post("/api/tb-connection/test")
    def test_tb_connection(req: TbConnReq, conn: Db, user: User):
        """입력한 값으로 TB 에 로그인 1회 + 내 정보 조회 1회 (저장하지 않음). 재시도하지 않는다 —
        잘못된 비밀번호로 반복 로그인하면 TB가 계정을 잠글 수 있으므로."""
        require(user, "ADMIN")
        from ..scheduler.worker import tls_verify
        from ..tb.client import AuthFailed, TbClient, TbError
        from ..tb.ratelimit import AdaptiveRateLimiter
        try:
            url = tbconn.validate_url(req.url)
        except ValueError as e:
            raise HTTPException(400, str(e))
        password = req.password
        if not password:
            stored = tbconn.load(conn, settings)
            if stored["password"] and (blocked := tbconn.reuse_blocked(stored["url"], stored["verify_tls"],
                                                                       url, req.verify_tls)):
                raise HTTPException(400, blocked)
            password = stored["password"]
        if not req.username.strip() or not password:
            raise HTTPException(400, "TB 계정과 비밀번호를 입력하세요")
        s = Settings(tb_verify_tls=req.verify_tls, tb_ca_bundle=settings.tb_ca_bundle)
        client = TbClient(url, req.username.strip(), password, AdaptiveRateLimiter(5.0, 0.1),
                          timeout=min(settings.tb_timeout_s, 15.0), verify=tls_verify(s), transport=tb_transport,
                          max_retries=0)
        result: dict
        try:
            client.login()
            me = client.get("/api/auth/user", category="auth") or {}
            authority = me.get("authority")
            msg = f"연결 성공 — {me.get('email') or req.username} ({authority or '권한 알 수 없음'})"
            if authority and authority != "TENANT_ADMIN":
                msg += ". 테넌트 관리자 계정이 아니면 일부 디바이스·에셋을 읽지 못할 수 있습니다"
            result = {"ok": True, "message": msg, "authority": authority}
        except AuthFailed:
            result = {"ok": False, "message": "TB 로그인 거부 — 계정·비밀번호를 확인하세요"}
        except TbError as e:
            # 응답 본문은 돌려주지 않는다 — 임의 주소를 시험해 내부망 응답을 읽는 데 쓰이지 않도록 상태만
            if e.status is None:
                why = "시간 초과" if getattr(e, "timed_out", False) else "연결할 수 없음"
                msg = f"TB 연결 실패: {why} (주소·방화벽·TLS 인증서를 확인하세요)"
            elif e.status == 404:
                msg = "TB 연결 실패: HTTP 404 — ThingsBoard 주소가 맞는지 확인하세요"
            else:
                msg = f"TB 연결 실패: HTTP {e.status}"
            result = {"ok": False, "message": msg}
        except ValueError:
            result = {"ok": False, "message": "ThingsBoard 응답이 아닙니다 — 주소를 확인하세요"}
        finally:
            client.close()
        users.audit(conn, user["id"], user["login"], "TB_CONNECTION_TEST", url,
                    {"username": req.username.strip(), "ok": result["ok"]})
        return result

    # -- 엔티티 ------------------------------------------------------------------
    @app.get("/api/entities")
    def list_entities(conn: Db, user: User, entity_type: str | None = None, q_: str | None = Query(None, alias="q"),
                      profile: str | None = None, limit: int = Query(100, le=1000), offset: int = 0):
        where, args = scope_sql(conn, user)
        sql = f"SELECT e.* FROM entity e WHERE e.deleted_ms IS NULL AND {where}"
        if entity_type:
            sql += " AND e.entity_type=?"
            args.append(entity_type)
        if profile:
            sql += " AND e.profile=?"
            args.append(profile)
        if q_:
            sql += " AND (e.name LIKE ? OR e.label LIKE ?)"
            args += [f"%{q_}%", f"%{q_}%"]
        total = conn.execute(sql.replace("SELECT e.*", "SELECT COUNT(*)"), args).fetchone()[0]
        sql = sql.replace("SELECT e.*", "SELECT e.*, (SELECT COUNT(*) FROM ts_key k WHERE k.entity_id=e.id) AS key_count,"
                          " (SELECT COUNT(*) FROM relation r WHERE r.from_id=e.id OR r.to_id=e.id) AS relation_count")
        rows = conn.execute(sql + " ORDER BY e.entity_type, e.name LIMIT ? OFFSET ?", [*args, limit, offset])
        return {"total": total, "items": [_entity_out(r) | {"key_count": r["key_count"],
                                                            "relation_count": r["relation_count"]} for r in rows]}

    @app.get("/api/entities-facets")
    def entity_facets(conn: Db, user: User):
        """필터용: 유형·프로파일별 엔티티 수 (범위 적용)."""
        where, args = scope_sql(conn, user)
        rows = conn.execute(f"SELECT e.entity_type, e.profile, COUNT(*) n FROM entity e WHERE e.deleted_ms IS NULL"
                            f" AND {where} GROUP BY 1, 2 ORDER BY 1, 3 DESC", args)
        return [dict(r) for r in rows]

    @app.get("/api/entities/{entity_id}")
    def entity_detail(entity_id: str, conn: Db, user: User):
        where, args = scope_sql(conn, user)
        e = conn.execute(f"SELECT e.* FROM entity e WHERE e.id=? AND {where}", [entity_id, *args]).fetchone()
        if e is None:
            raise HTTPException(404, "엔티티를 찾을 수 없습니다")
        rel_sql = (
            "SELECT r.*, e.name AS other_name, e.entity_type AS other_type FROM relation r JOIN entity e ON e.id = r.{o}"
            f" WHERE r.{{s}}=? AND e.deleted_ms IS NULL AND {where}")
        rel_from = conn.execute(rel_sql.format(o="to_id", s="from_id"), [entity_id, *args]).fetchall()
        rel_to = conn.execute(rel_sql.format(o="from_id", s="to_id"), [entity_id, *args]).fetchall()
        attrs = conn.execute("SELECT scope, key, value_json, last_update_ts FROM attribute WHERE entity_id=?"
                             " ORDER BY scope, key", (entity_id,)).fetchall()
        keys = conn.execute(
            "SELECT k.key, k.first_seen_ms, p.interval_s, p.irregular, p.tier, p.last_ts, p.value_kind, p.profiled_ms"
            " FROM ts_key k LEFT JOIN key_profile p ON p.entity_id=k.entity_id AND p.key=k.key"
            " WHERE k.entity_id=? ORDER BY k.key", (entity_id,)).fetchall()
        return {
            **_entity_out(e),
            "relations_out": [{"type": r["rel_type"], "to_id": r["to_id"], "to_name": r["other_name"],
                               "to_type": r["other_type"]} for r in rel_from],
            "relations_in": [{"type": r["rel_type"], "from_id": r["from_id"], "from_name": r["other_name"],
                              "from_type": r["other_type"]} for r in rel_to],
            "attributes": [{"scope": a["scope"], "key": a["key"], "value": loads(a["value_json"]),
                            "last_update_ts": a["last_update_ts"]} for a in attrs],
            "timeseries_keys": [dict(k) | _key_extra(conn, entity_id, k["key"]) for k in keys],
            "attribute_roles": {f'{r["scope"]}.{r["key"]}': {"role": r["role"], "dynamic": bool(r["dynamic"])}
                                for r in conn.execute("SELECT scope, key, role, dynamic FROM key_analysis"
                                                      " WHERE entity_id=? AND source='ATTR'", (entity_id,))},
            "quality_score": (conn.execute("SELECT score FROM quality_score WHERE entity_id=? AND key=''",
                                           (entity_id,)).fetchone() or [None])[0],
        }

    @app.get("/api/changes")
    def changes(conn: Db, user: User, entity_id: str | None = None, change_type: str | None = None,
                since_ms: int | None = None, limit: int = Query(200, le=2000)):
        where, args = scope_sql(conn, user)
        sql = ("SELECT c.*, e.name AS entity_name FROM metadata_change c LEFT JOIN entity e ON e.id = c.entity_id"
               f" WHERE {where}")
        if entity_id:
            sql += " AND c.entity_id=?"
            args.append(entity_id)
        if change_type:
            sql += " AND c.change_type=?"
            args.append(change_type)
        if since_ms:
            sql += " AND c.ts_ms >= ?"
            args.append(since_ms)
        rows = conn.execute(sql + " ORDER BY c.id DESC LIMIT ?", [*args, limit]).fetchall()
        out = [{**{k: r[k] for k in ("id", "cycle_id", "ts_ms", "entity_id", "entity_type", "entity_name",
                                     "change_type", "field")},
                "before": loads(r["before_json"]), "after": loads(r["after_json"])} for r in rows]
        # 관계 변경: 대상 엔티티 이름을 붙여 사람이 읽을 수 있게 (삭제된 엔티티 포함)
        ids = {v["to_id"] for c in out for v in (c["before"], c["after"]) if isinstance(v, dict) and "to_id" in v}
        if ids:
            names = {r["id"]: r["name"] for r in conn.execute(
                f"SELECT id, name FROM entity WHERE id IN ({','.join('?' * len(ids))})", list(ids))}
            for c in out:
                for v in (c["before"], c["after"]):
                    if isinstance(v, dict) and "to_id" in v:
                        v["to_name"] = names.get(v["to_id"])
        return out

    @app.get("/api/scheduler/metrics")
    def scheduler_metrics(conn: Db, user: User, minutes: int = Query(60, ge=5, le=1440)):
        """분 단위 TB 요청 수·지연·부하 오류 (스케줄러 화면 그래프용)."""
        require(user, "ADMIN", "ANALYST")
        end = now_ms() // 60_000 * 60_000 + 60_000
        start = end - minutes * 60_000
        buckets: dict[int, list] = {}
        for r in conn.execute("SELECT ts_ms, latency_ms, status FROM tb_request_log WHERE ts_ms >= ?", (start,)):
            buckets.setdefault((r["ts_ms"] - start) // 60_000, []).append(r)
        out = []
        for i in range(minutes):
            rows = buckets.get(i, [])
            lat = sorted(r["latency_ms"] for r in rows)
            out.append({
                "ts_ms": start + i * 60_000,
                "requests": len(rows),
                "p95_ms": round(lat[max(0, int(len(lat) * 0.95) - 1)]) if lat else None,
                "load_errors": sum(1 for r in rows if r["status"] is None or r["status"] == 429
                                   or r["status"] >= 500),
            })
        return out

    @app.get("/api/customers")
    def customers(conn: Db, user: User):
        scope = users.customer_scope(conn, user)
        rows = conn.execute("SELECT c.*, (SELECT COUNT(*) FROM entity e WHERE e.owner_id=c.id AND e.deleted_ms IS NULL)"
                            " AS entities FROM customer c ORDER BY title").fetchall()
        return [dict(r) for r in rows if scope is None or r["id"] in scope]

    # -- 데이터 카탈로그 (Phase 2) ---------------------------------------------------
    @app.get("/api/catalog/meta")
    def catalog_meta(user: User):
        return {"semantics": {k: {"ko": v["ko"], "default_unit": v["default_unit"]} for k, v in SEMANTICS.items()},
                "roles": {k: v["ko"] for k, v in ATTRIBUTE_ROLES.items()},
                "data_types": {k or "": v for k, v in DATA_TYPE_KO.items()},
                "checks": CHECK_KO}

    @app.get("/api/catalog/keys")
    def catalog_keys(conn: Db, user: User, status: str | None = None, semantic: str | None = None,
                     q_: str | None = Query(None, alias="q")):
        """텔레메트리 키를 (프로파일, 키 이름) 단위로 묶어 보여준다 — 검토·확정도 이 단위."""
        where, args = scope_sql(conn, user)
        rows = conn.execute(
            "SELECT e.profile, a.key, a.data_type, a.semantic, a.unit, a.unit_source, a.confidence, a.status,"
            " a.evidence_json, a.alternatives_json, p.tier, p.interval_s, s.score"
            " FROM key_analysis a JOIN entity e ON e.id=a.entity_id"
            " LEFT JOIN key_profile p ON p.entity_id=a.entity_id AND p.key=a.key"
            " LEFT JOIN quality_score s ON s.entity_id=a.entity_id AND s.key=a.key"
            f" WHERE a.source='TS' AND e.deleted_ms IS NULL AND {where}", args).fetchall()
        groups: dict = {}
        for r in rows:
            g = groups.setdefault((r["profile"], r["key"]), {"profile": r["profile"], "key": r["key"], "entities": 0,
                                                               "_sem": {}, "_dt": {}, "_tier": {}, "_conf": [],
                                                               "_scores": [], "_iv": [], "status": "AUTO",
                                                               "unit": None, "evidence": None, "alternatives": []})
            g["entities"] += 1
            for f, v in (("_sem", r["semantic"]), ("_dt", r["data_type"]), ("_tier", r["tier"])):
                g[f][v] = g[f].get(v, 0) + 1
            g["_conf"].append(r["confidence"] or 0)
            if r["score"] is not None:
                g["_scores"].append(r["score"])
            if r["interval_s"]:
                g["_iv"].append(r["interval_s"])
            rank = {"CONFIRMED": 3, "REVIEW": 2, "AUTO": 1}
            if r["status"] == "CONFIRMED" or (rank[r["status"]] > rank[g["status"]] and g["status"] != "CONFIRMED"):
                g["status"] = r["status"]
            if g["evidence"] is None or r["status"] == "REVIEW":
                g["evidence"], g["alternatives"], g["unit"] = loads(r["evidence_json"]), loads(r["alternatives_json"]), r["unit"]
                g["unit_source"] = r["unit_source"]
        out = []
        for g in groups.values():
            sem = max(g["_sem"], key=g["_sem"].get)
            item = {k: v for k, v in g.items() if not k.startswith("_")} | {
                "semantic": sem, "semantic_split": len(g["_sem"]) > 1,
                "data_type": max(g["_dt"], key=lambda k: g["_dt"][k]),
                "tiers": g["_tier"], "confidence": round(min(g["_conf"]), 2),
                "interval_s": min(g["_iv"]) if g["_iv"] else None,
                "quality_avg": round(sum(g["_scores"]) / len(g["_scores"])) if g["_scores"] else None}
            if status and item["status"] != status:
                continue
            if semantic and item["semantic"] != semantic:
                continue
            if q_ and q_.lower() not in item["key"].lower():
                continue
            out.append(item)
        out.sort(key=lambda i: ({"REVIEW": 0, "AUTO": 1, "CONFIRMED": 2}[i["status"]], i["semantic"], i["key"]))
        return out

    @app.get("/api/catalog/semantic-groups")
    def semantic_groups(conn: Db, user: User):
        """같은 의미의 키 묶음 — 이름이 달라도 같은 의미면 한 그룹 (계획서 §5.0 (4))."""
        where, args = scope_sql(conn, user)
        rows = conn.execute(
            "SELECT a.semantic, a.key, a.unit, COUNT(*) n FROM key_analysis a JOIN entity e ON e.id=a.entity_id"
            f" WHERE a.source='TS' AND e.deleted_ms IS NULL AND {where} AND a.status IN ('AUTO','CONFIRMED')"
            " GROUP BY 1, 2, 3 ORDER BY 1, 4 DESC", args).fetchall()
        out: dict = {}
        for r in rows:
            g = out.setdefault(r["semantic"], {"semantic": r["semantic"],
                                               "ko": SEMANTICS.get(r["semantic"], {}).get("ko", "모름"),
                                               "keys": [], "entities": 0, "units": set()})
            g["keys"].append({"key": r["key"], "entities": r["n"], "unit": r["unit"]})
            g["entities"] += r["n"]
            if r["unit"]:
                g["units"].add(r["unit"])
        return sorted(({**g, "units": sorted(g["units"])} for g in out.values()), key=lambda g: -g["entities"])

    @app.get("/api/catalog/attributes")
    def catalog_attributes(conn: Db, user: User):
        where, args = scope_sql(conn, user)
        rows = conn.execute(
            "SELECT a.scope, a.key, a.role, SUM(a.dynamic) dyn, COUNT(*) n FROM key_analysis a"
            f" JOIN entity e ON e.id=a.entity_id WHERE a.source='ATTR' AND e.deleted_ms IS NULL AND {where}"
            " GROUP BY 1, 2, 3 ORDER BY 3, 5 DESC", args).fetchall()
        return [{"scope": r["scope"], "key": r["key"], "role": r["role"], "entities": r["n"],
                 "dynamic": r["dyn"] > 0} for r in rows]

    @app.get("/api/catalog/rules")
    def list_rules(conn: Db, user: User):
        return [dict(r) for r in conn.execute("SELECT * FROM semantic_rule ORDER BY created_ms DESC")]

    def _reanalyze(conn, profile, key):
        sql = "SELECT DISTINCT e.id FROM entity e JOIN ts_key k ON k.entity_id=e.id WHERE k.key=? AND e.deleted_ms IS NULL"
        args = [key]
        if profile is not None:
            sql += " AND e.profile IS ?"
            args.append(profile)
        ids = [r[0] for r in conn.execute(sql, args)]
        for eid in ids:
            analyze_entity(conn, eid)
        return len(ids)

    @app.post("/api/catalog/rules")
    def add_rule(req: RuleReq, conn: Db, user: User):
        """의미 확정 (사용자 피드백). 같은 (프로파일, 키)에 다시 저장하면 덮어쓴다. 해당 엔티티만 즉시 재분석."""
        require(user, "ADMIN", "ANALYST")
        if req.semantic != "unknown" and req.semantic not in SEMANTICS:
            raise HTTPException(400, f"알 수 없는 의미: {req.semantic}")
        conn.execute("DELETE FROM semantic_rule WHERE key=? AND profile IS ?", (req.key, req.profile))
        conn.execute("INSERT INTO semantic_rule (profile, key, semantic, unit, created_by, created_ms)"
                     " VALUES (?,?,?,?,?,?)", (req.profile, req.key, req.semantic, req.unit, user["login"], now_ms()))
        n = _reanalyze(conn, req.profile, req.key)
        users.audit(conn, user["id"], user["login"], "SEMANTIC_CONFIRM", f"{req.profile or '*'}/{req.key}",
                    {"semantic": req.semantic, "unit": req.unit})
        return {"reanalyzed_entities": n}

    @app.delete("/api/catalog/rules/{rule_id}")
    def delete_rule(rule_id: int, conn: Db, user: User):
        require(user, "ADMIN", "ANALYST")
        r = conn.execute("SELECT * FROM semantic_rule WHERE id=?", (rule_id,)).fetchone()
        if r is None:
            raise HTTPException(404, "확정 기록이 없습니다")
        conn.execute("DELETE FROM semantic_rule WHERE id=?", (rule_id,))
        n = _reanalyze(conn, r["profile"], r["key"])
        users.audit(conn, user["id"], user["login"], "SEMANTIC_UNCONFIRM", f"{r['profile'] or '*'}/{r['key']}")
        return {"reanalyzed_entities": n}

    # -- 데이터 품질 (Phase 2 [B]) -------------------------------------------------
    @app.get("/api/quality/summary")
    def quality_summary(conn: Db, user: User):
        where, args = scope_sql(conn, user)
        scores = conn.execute(
            "SELECT e.id, e.name, e.entity_type, e.profile, s.score FROM quality_score s JOIN entity e ON e.id=s.entity_id"
            f" WHERE s.key='' AND e.deleted_ms IS NULL AND {where} ORDER BY s.score, e.name", args).fetchall()
        buckets = {"90~100": 0, "70~89": 0, "50~69": 0, "0~49": 0}
        for r in scores:
            s = r["score"]
            buckets["90~100" if s >= 90 else "70~89" if s >= 70 else "50~69" if s >= 50 else "0~49"] += 1
        by_check = conn.execute(
            "SELECT f.check_type, f.severity, COUNT(*) n FROM quality_finding f JOIN entity e ON e.id=f.entity_id"
            f" WHERE f.resolved_ms IS NULL AND e.deleted_ms IS NULL AND {where} GROUP BY 1, 2 ORDER BY 3 DESC",
            args).fetchall()
        return {"entities_scored": len(scores),
                "average": round(sum(r["score"] for r in scores) / len(scores)) if scores else None,
                "buckets": buckets,
                "open_by_check": [{"check": r["check_type"], "check_ko": CHECK_KO.get(r["check_type"]),
                                   "severity": r["severity"], "count": r["n"]} for r in by_check],
                "worst": [dict(r) for r in scores[:10]]}

    @app.get("/api/quality/findings")
    def quality_findings(conn: Db, user: User, severity: str | None = None, check: str | None = None,
                         entity_id: str | None = None, include_resolved: bool = False,
                         limit: int = Query(500, le=5000)):
        where, args = scope_sql(conn, user)
        sql = ("SELECT f.*, e.name AS entity_name, e.profile FROM quality_finding f JOIN entity e ON e.id=f.entity_id"
               f" WHERE e.deleted_ms IS NULL AND {where}")
        if not include_resolved:
            sql += " AND f.resolved_ms IS NULL"
        for col, val in (("f.severity", severity), ("f.check_type", check), ("f.entity_id", entity_id)):
            if val:
                sql += f" AND {col}=?"
                args.append(val)
        sql += (" ORDER BY CASE f.severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,"
                " f.last_detected_ms DESC LIMIT ?")
        rows = conn.execute(sql, [*args, limit]).fetchall()
        return [{k: r[k] for k in ("id", "entity_id", "entity_name", "profile", "key", "check_type", "severity",
                                   "message", "first_detected_ms", "last_detected_ms", "resolved_ms")}
                | {"check_ko": CHECK_KO.get(r["check_type"]), "detail": loads(r["detail_json"])} for r in rows]

    # -- 관계 구조 (Phase 3) -----------------------------------------------------
    def load_topology(conn, user, rel_types: list[str] | None = None):
        where, args = scope_sql(conn, user)
        rows = conn.execute(
            "SELECT e.id, e.entity_type, e.name, e.label, e.profile, e.owner_id, e.owner_name, s.score AS quality_score"
            " FROM entity e LEFT JOIN quality_score s ON s.entity_id=e.id AND s.key=''"
            f" WHERE e.deleted_ms IS NULL AND {where}", args).fetchall()
        nodes = {r["id"]: dict(r) for r in rows}
        edges = [(r["from_id"], r["to_id"], r["rel_type"]) for r in conn.execute(
            "SELECT from_id, to_id, rel_type FROM relation") if r["from_id"] in nodes and r["to_id"] in nodes]
        t = topo_mod.Topology(nodes, edges, set(rel_types or settings.hierarchy_relations))
        cparent = {r["id"]: r["parent_id"] for r in conn.execute("SELECT id, parent_id FROM customer")}
        groups: dict[str, set[str]] = {}
        for r in conn.execute("SELECT m.entity_id, g.name FROM entity_group_member m JOIN entity_group g ON g.id=m.group_id"):
            if r["entity_id"] in nodes:
                groups.setdefault(r["entity_id"], set()).add(r["name"])
        issues = topo_mod.analyze(t, customer_parent=cparent, groups_of=groups, max_depth=settings.max_hierarchy_depth)
        return t, issues, groups

    def _issue_out(t, i):
        return {"type": i.type, "type_ko": topo_mod.ISSUE_KO[i.type], "severity": i.severity,
                "entity_id": i.entity_id, "entity_name": t.nodes[i.entity_id]["name"],
                "entity_type": t.nodes[i.entity_id]["entity_type"], "profile": t.nodes[i.entity_id]["profile"],
                "message": i.message,
                "related": [{"id": r, "name": t.nodes[r]["name"]} for r in i.related if r in t.nodes]}

    @app.get("/api/topology")
    def topology(conn: Db, user: User, rel_types: str | None = None):
        """관계 그래프 + 구조 이슈 + 통계 (권한 범위 안의 엔티티만)."""
        rts = [r for r in (rel_types or "").split(",") if r] or None
        t, issues, groups = load_topology(conn, user, rts)
        open_f = {r["entity_id"]: r["n"] for r in conn.execute(
            "SELECT entity_id, COUNT(*) n FROM quality_finding WHERE resolved_ms IS NULL AND severity='critical'"
            " GROUP BY entity_id")}
        issue_count: dict[str, int] = {}
        for i in issues:
            issue_count[i.entity_id] = issue_count.get(i.entity_id, 0) + 1
        st = topo_mod.stats(t)
        return {
            "hierarchy_relations": sorted(t.hierarchy_types),
            "nodes": [{**{k: n[k] for k in ("id", "entity_type", "name", "profile", "owner_name", "quality_score")},
                       "topology_issues": issue_count.get(n["id"], 0), "critical_findings": open_f.get(n["id"], 0),
                       "groups": sorted(groups.get(n["id"], []))} for n in t.nodes.values()],
            "edges": [{"from": f, "to": to, "type": rt, "hierarchy": rt in t.hierarchy_types} for f, to, rt in t.edges],
            "roots": t.roots,
            "issues": sorted((_issue_out(t, i) for i in issues),
                             key=lambda x: ({"critical": 0, "warning": 1, "info": 2}[x["severity"]], x["type"], x["entity_name"] or "")),
            "stats": {**st, "entities": dict(st["entities"]), "profiles": dict(st["profiles"]),
                      "relation_types": dict(st["relation_types"])},
        }

    @app.get("/api/topology/tree")
    def topology_tree(conn: Db, user: User):
        """계층 트리 (루트 에셋 → 자식). 계층 밖 엔티티는 별도 목록."""
        t, _, _ = load_topology(conn, user)

        def node(nid, seen):
            n = t.nodes[nid]
            kids = [] if nid in seen else sorted(set(t.children.get(nid, [])), key=lambda c: (
                t.nodes[c]["entity_type"] != "ASSET", t.nodes[c]["name"] or ""))
            return {"id": nid, "name": n["name"], "entity_type": n["entity_type"], "profile": n["profile"],
                    "quality_score": n["quality_score"],
                    "children": [node(c, seen | {nid}) for c in kids if c not in seen]}
        in_tree = set(t.roots) | {d for r in t.roots for d in t.descendants(r)}
        outside = [n for n in t.nodes.values() if n["id"] not in in_tree]
        return {"roots": [node(r, set()) for r in t.roots],
                "outside": sorted(({"id": n["id"], "name": n["name"], "entity_type": n["entity_type"],
                                    "profile": n["profile"]} for n in outside), key=lambda n: n["name"] or "")}

    @app.get("/api/entities/{entity_id}/overview")
    def entity_overview(entity_id: str, conn: Db, user: User):
        """[A] 엔티티 360° — 위치(경로), 형제, 하위 요약, 구조 이슈, 품질 요약, 요약 문장(템플릿)."""
        t, issues, groups = load_topology(conn, user)
        if entity_id not in t.nodes:
            raise HTTPException(404, "엔티티를 찾을 수 없습니다")
        e = t.nodes[entity_id]
        path = [{"id": p, "name": t.nodes[p]["name"], "entity_type": t.nodes[p]["entity_type"]}
                for p in t.path_to_root(entity_id)]
        parents = sorted(set(t.parents.get(entity_id, [])))
        siblings = sorted({c for p in parents for c in t.children.get(p, []) if c != entity_id},
                          key=lambda c: t.nodes[c]["name"] or "")
        desc = t.descendants(entity_id)
        my_issues = [_issue_out(t, i) for i in issues if i.entity_id == entity_id]
        sub_issues = [_issue_out(t, i) for i in issues if i.entity_id in desc]

        def findings_of(ids):
            if not ids:
                return []
            marks = ",".join("?" * len(ids))
            return conn.execute(f"SELECT entity_id, key, check_type, severity, message FROM quality_finding"
                                f" WHERE resolved_ms IS NULL AND entity_id IN ({marks})", list(ids)).fetchall()
        my_findings = findings_of([entity_id])
        sub_findings = findings_of(list(desc))
        sub_scores = [t.nodes[d]["quality_score"] for d in desc if t.nodes[d]["quality_score"] is not None]
        sem_rows = conn.execute("SELECT entity_id, semantic FROM key_analysis WHERE source='TS'"
                                " AND status IN ('AUTO','CONFIRMED') AND semantic != 'unknown'").fetchall()
        sems: dict[str, set[str]] = {}
        for r in sem_rows:
            sems.setdefault(r["entity_id"], set()).add(r["semantic"])
        my_sems = sems.get(entity_id, set())
        # 형제 대부분(60%↑)이 가진 의미인데 나에게 없는 것 → 측정 공백 후보 (Phase 5 [F] 의 예고)
        same_type_sibs = [s for s in siblings if t.nodes[s]["entity_type"] == e["entity_type"]]
        sib_sem_count: dict[str, int] = {}
        for s in same_type_sibs:
            for sm in sems.get(s, set()):
                sib_sem_count[sm] = sib_sem_count.get(sm, 0) + 1
        missing = sorted(sm for sm, n in sib_sem_count.items()
                         if len(same_type_sibs) >= 2 and n >= 0.6 * len(same_type_sibs) and sm not in my_sems)

        summary = []
        kind = "디바이스" if e["entity_type"] == "DEVICE" else "에셋"
        if path:
            summary.append(f"{' › '.join(p['name'] for p in path)} 아래의 {e['profile'] or ''} {kind}입니다.")
        elif t.children.get(entity_id):
            summary.append(f"최상위 {kind}입니다. 하위 엔티티 {len(desc)}개.")
        else:
            summary.append(f"어떤 계층에도 속하지 않은 {kind}입니다.")
        if e["quality_score"] is not None:
            crit = [f for f in my_findings if f["severity"] == "critical"]
            summary.append(f"품질 {e['quality_score']}점" + (f" — {', '.join(sorted({f['message'] for f in crit}))}" if crit else "."))
        if sub_scores:
            summary.append(f"하위 엔티티 평균 품질 {round(sum(sub_scores) / len(sub_scores))}점, "
                           f"미해결 품질 문제 {len(sub_findings)}건.")
        for i in my_issues:
            summary.append(f"구조: {i['type_ko']} — {i['message']}")
        if missing:
            ko = {k: v["ko"] for k, v in SEMANTICS.items()}
            summary.append(f"형제 대부분이 측정하는 {', '.join(ko.get(m, m) for m in missing)} 가(이) 이 엔티티에는 없습니다.")
        children_profiles: dict[str, int] = {}
        for d in t.children.get(entity_id, []):
            k = f"{t.nodes[d]['entity_type']}:{t.nodes[d]['profile'] or '(없음)'}"
            children_profiles[k] = children_profiles.get(k, 0) + 1
        return {
            "id": entity_id, "summary": summary, "path": path,
            "parents": [{"id": p, "name": t.nodes[p]["name"]} for p in parents],
            "siblings": [{"id": s, "name": t.nodes[s]["name"], "entity_type": t.nodes[s]["entity_type"],
                          "profile": t.nodes[s]["profile"], "quality_score": t.nodes[s]["quality_score"],
                          "semantics": sorted(sems.get(s, set()))} for s in siblings],
            "children_by_profile": children_profiles,
            "descendants": len(desc),
            "subtree_quality": {"avg": round(sum(sub_scores) / len(sub_scores)) if sub_scores else None,
                                "critical": sum(1 for f in sub_findings if f["severity"] == "critical"),
                                "warning": sum(1 for f in sub_findings if f["severity"] == "warning")},
            "subtree_issues": sub_issues[:50],
            "issues": my_issues,
            "groups": sorted(groups.get(entity_id, [])),
            "semantics": sorted(my_sems),
            "missing_vs_siblings": missing,
            "correlation": None,  # Phase 5 에서 '상관 높은 엔티티 Top 10' 제공
            "consistency_issues": [_cissue_out(t, i) for i in compute_consistency(conn, user, t)[1]
                                   if i.entity_id == entity_id],
        }

    # -- 속성 정합성 + 표준 키 이름 (Phase 4) -------------------------------------------
    def load_rules(conn) -> dict:
        row = conn.execute("SELECT value_json FROM app_setting WHERE key='consistency_rules'").fetchone()
        return {**cons.DEFAULT_RULES, **(loads(row["value_json"]) if row else {})}

    def compute_consistency(conn, user, t=None):
        if t is None:
            t, _, _ = load_topology(conn, user)
        rules = load_rules(conn)
        ids = set(t.nodes)
        attrs: dict[str, dict] = {}
        keys_of: dict[str, set[str]] = {}
        order = {"SERVER_SCOPE": 0, "SHARED_SCOPE": 1, "CLIENT_SCOPE": 2}
        for r in sorted(conn.execute("SELECT entity_id, scope, key, value_json FROM attribute").fetchall(),
                        key=lambda r: order.get(r["scope"], 9)):
            if r["entity_id"] not in ids:
                continue
            attrs.setdefault(r["entity_id"], {}).setdefault(r["key"], loads(r["value_json"]))
            if r["key"] not in TB_DYNAMIC_ATTRIBUTES:
                keys_of.setdefault(r["entity_id"], set()).add(f'ATTR:{r["scope"]}.{r["key"]}')
        for r in conn.execute("SELECT entity_id, key FROM ts_key"):
            if r["entity_id"] in ids:
                keys_of.setdefault(r["entity_id"], set()).add(f'TS:{r["key"]}')
        members: dict[str, list[str]] = {}
        for nid, n in t.nodes.items():
            members.setdefault(f'{n["entity_type"]}:{n["profile"] or "(없음)"}', []).append(nid)
        templates = cons.profile_templates(members, keys_of, rules["coverage_threshold"], rules["coverage_min_entities"])
        last_data = {r["entity_id"]: r["m"] for r in conn.execute(
            "SELECT entity_id, MAX(last_ts) m FROM key_profile GROUP BY entity_id")}
        issues = (cons.inheritance_issues(t, attrs, rules["inherit_keys"])
                  + cons.missing_key_issues(templates, members, keys_of, {i: n["name"] for i, n in t.nodes.items()},
                                            {(r["entity_id"], r["key"]): r["semantic"] for r in conn.execute(
                                                "SELECT entity_id, key, semantic FROM key_analysis WHERE source='TS'"
                                                " AND status IN ('AUTO','CONFIRMED') AND semantic != 'unknown'")})
                  + cons.coordinate_issues(t, attrs, rules["coord_max_km"])
                  + cons.inactivity_issues({i: n for i, n in t.nodes.items() if n["entity_type"] == "DEVICE"},
                                           attrs, last_data, now_ms(), rules["inactive_days"]))
        return t, issues, templates, rules

    def _cissue_out(t, i):
        n = t.nodes[i.entity_id]
        return {"type": i.type, "type_ko": cons.ISSUE_KO[i.type], "severity": i.severity, "entity_id": i.entity_id,
                "entity_name": n["name"], "entity_type": n["entity_type"], "profile": n["profile"],
                "key": i.key, "message": i.message, "detail": i.detail}

    @app.get("/api/consistency")
    def consistency(conn: Db, user: User):
        t, issues, _, rules = compute_consistency(conn, user)
        out = sorted((_cissue_out(t, i) for i in issues),
                     key=lambda x: ({"critical": 0, "warning": 1, "info": 2}[x["severity"]], x["type"], x["entity_name"] or ""))
        by_type: dict[str, int] = {}
        for i in out:
            by_type[i["type"]] = by_type.get(i["type"], 0) + 1
        return {"issues": out, "by_type": by_type, "type_ko": cons.ISSUE_KO, "rules": rules}

    @app.get("/api/consistency/templates")
    def consistency_templates(conn: Db, user: User):
        """프로파일 템플릿: 프로파일별 키 보유율 (기준 이상 = 필수)."""
        t, _, templates, rules = compute_consistency(conn, user)
        return {"rules": rules, "profiles": [{"profile": p, "entities": len([n for n in t.nodes.values()
                                                                             if f'{n["entity_type"]}:{n["profile"] or "(없음)"}' == p]),
                                              "keys": rows} for p, rows in sorted(templates.items())]}

    @app.get("/api/consistency/rules")
    def get_rules(conn: Db, user: User):
        return load_rules(conn)

    @app.put("/api/consistency/rules")
    def put_rules(req: RulesReq, conn: Db, user: User):
        require(user, "ADMIN")
        if not (0.5 <= req.coverage_threshold <= 1.0) or req.coverage_min_entities < 2 or req.coord_max_km <= 0 \
                or req.inactive_days <= 0:
            raise HTTPException(400, "규칙 값이 범위를 벗어났습니다 (보유율 0.5~1, 최소 엔티티 2 이상, 거리·일수 0 초과)")
        val = req.model_dump() | {"inherit_keys": [k.strip() for k in req.inherit_keys if k.strip()]}
        conn.execute("INSERT INTO app_setting (key, value_json, updated_by, updated_ms) VALUES ('consistency_rules', ?, ?, ?)"
                     " ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_by=excluded.updated_by,"
                     " updated_ms=excluded.updated_ms", (json.dumps(val, ensure_ascii=False), user["login"], now_ms()))
        users.audit(conn, user["id"], user["login"], "RULES_UPDATE", "consistency", val)
        return val

    def naming(conn, user):
        where, args = scope_sql(conn, user)
        ts_rows = [dict(r) for r in conn.execute(
            "SELECT a.entity_id, e.profile, a.key, a.semantic, a.unit, a.status FROM key_analysis a"
            f" JOIN entity e ON e.id=a.entity_id WHERE a.source='TS' AND e.deleted_ms IS NULL AND {where}", args)]
        attr_rows = [dict(r) for r in conn.execute(
            "SELECT a.entity_id, e.profile, a.scope, a.key FROM attribute a JOIN entity e ON e.id=a.entity_id"
            f" WHERE e.deleted_ms IS NULL AND {where}", args) if r["key"] not in TB_DYNAMIC_ATTRIBUTES]
        props = cons.naming_proposals(ts_rows, attr_rows)
        dec = {r["proposal_id"]: dict(r) for r in conn.execute("SELECT * FROM naming_decision")}
        names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM entity")}
        for p in props:
            d = dec.get(p["id"])
            p["status"] = d["status"] if d else "PROPOSED"
            if d and d["proposed_key"]:
                p["proposed_key"] = d["proposed_key"]
                p["renames"] = cons.renames_for(p["members"], d["proposed_key"])
            if d and d["proposed_unit"]:
                p["proposed_unit"] = d["proposed_unit"]
            p["decided_by"] = d["decided_by"] if d else None
            for r in p["renames"]:
                r["entity_name"] = names.get(r["entity_id"])
            p.pop("members", None)
        return props

    @app.get("/api/naming/proposals")
    def naming_proposals(conn: Db, user: User):
        return naming(conn, user)

    @app.post("/api/naming/decisions")
    def naming_decision(req: NamingDecisionReq, conn: Db, user: User):
        require(user, "ADMIN", "ANALYST")
        if req.status not in ("ACCEPTED", "DISMISSED", "PROPOSED"):
            raise HTTPException(400, "status 는 ACCEPTED / DISMISSED / PROPOSED")
        if req.status == "PROPOSED":
            conn.execute("DELETE FROM naming_decision WHERE proposal_id=?", (req.id,))
        else:
            conn.execute("INSERT INTO naming_decision (proposal_id, status, proposed_key, proposed_unit, decided_by,"
                         " decided_ms) VALUES (?,?,?,?,?,?) ON CONFLICT(proposal_id) DO UPDATE SET status=excluded.status,"
                         " proposed_key=excluded.proposed_key, proposed_unit=excluded.proposed_unit,"
                         " decided_by=excluded.decided_by, decided_ms=excluded.decided_ms",
                         (req.id, req.status, (req.proposed_key or "").strip() or None,
                          (req.proposed_unit or "").strip() or None, user["login"], now_ms()))
        users.audit(conn, user["id"], user["login"], "NAMING_DECISION", req.id,
                    {"status": req.status, "proposed_key": req.proposed_key})
        return {"ok": True}

    @app.get("/api/consistency/export.csv")
    def export_csv(conn: Db, user: User, kind: str = "issues"):
        """정합성 이슈 목록 또는 채택한 키 이름 변경 목록 CSV (엑셀용 UTF-8 BOM)."""
        import csv
        import io
        from fastapi.responses import Response
        buf = io.StringIO()
        w = csv.writer(buf)
        if kind == "issues":
            t, issues, _, _ = compute_consistency(conn, user)
            w.writerow(["심각도", "종류", "엔티티", "엔티티 ID", "프로파일", "키", "내용"])
            for i in issues:
                n = t.nodes[i.entity_id]
                w.writerow([i.severity, cons.ISSUE_KO[i.type], n["name"], i.entity_id, n["profile"], i.key or "", i.message])
        elif kind == "renames":
            w.writerow(["엔티티", "엔티티 ID", "구분", "범위", "현재 키", "표준 키", "표준 단위"])
            for p in naming(conn, user):
                if p["status"] != "ACCEPTED":
                    continue
                for r in p["renames"]:
                    w.writerow([r.get("entity_name"), r["entity_id"], "텔레메트리" if p["kind"] == "TS" else "속성",
                                r.get("scope", ""), r["from"], r["to"], p["proposed_unit"] or ""])
        else:
            raise HTTPException(400, "kind 는 issues 또는 renames")
        users.audit(conn, user["id"], user["login"], "EXPORT", f"consistency:{kind}")
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="thinglens-{kind}.csv"'})

    # -- 시계열·상관 분석 (Phase 5) ------------------------------------------------
    store = TsStore(settings.ts_root, settings.raw_retention_h)

    def scope_ids(conn, user) -> set[str] | None:
        sc = users.customer_scope(conn, user)
        if sc is None:
            return None
        marks = ",".join("?" * len(sc)) or "''"
        return {r[0] for r in conn.execute(f"SELECT id FROM entity WHERE owner_id IN ({marks})", sorted(sc))}

    @app.get("/api/timeseries/series")
    def ts_series(conn: Db, user: User):
        """분석할 수 있는 시리즈 (수집된 숫자형 텔레메트리)."""
        names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM entity")}
        return [{k: c[k] for k in ("id", "entity_id", "name", "profile", "key", "semantic", "unit", "data_type",
                                   "tier", "interval_s", "last_ms", "parent_id", "label")}
                | {"parent": names.get(c["parent_id"])} for c in cs.series_catalog(conn, scope_ids(conn, user))]

    def _select(conn, user, req) -> list[dict]:
        cat = cs.series_catalog(conn, scope_ids(conn, user))
        if req.series:
            want = set(req.series)
            cat = [c for c in cat if c["id"] in want]
        elif req.asset_id:
            t, _, _ = load_topology(conn, user)
            if req.asset_id not in t.nodes:
                raise HTTPException(404, "에셋을 찾을 수 없습니다")
            sub = t.descendants(req.asset_id) | {req.asset_id}
            cat = [c for c in cat if c["entity_id"] in sub]
        else:
            raise HTTPException(400, "series 또는 asset_id 를 지정하세요")
        if req.semantics:
            cat = [c for c in cat if c["semantic"] in set(req.semantics)]
        elif req.asset_id:  # 의미를 안 고르면 장치 상태 값(배터리·신호 등)은 뺀다 — 서로 같은 모양이라 상관 상위를 덮음
            cat = [c for c in cat if c["semantic"] not in cs.DEVICE_HEALTH]
        if not cat:
            raise HTTPException(400, "조건에 맞는 수집된 시리즈가 없습니다")
        return cat

    @app.post("/api/analysis/correlation")
    def correlation(req: CorrReq, conn: Db, user: User):
        cat = _select(conn, user, req)
        try:
            return cs.run_analysis(conn, store, cat, hours=req.hours, resolution=req.resolution, method=req.method,
                                   difference=req.difference, remove_daily=req.remove_daily, tz=settings.timezone)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/analysis/pair")
    def pair(req: PairReq, conn: Db, user: User):
        cat = {c["id"]: c for c in cs.series_catalog(conn, scope_ids(conn, user))}
        if req.a not in cat or req.b not in cat:
            raise HTTPException(404, "시리즈를 찾을 수 없습니다")
        if req.resolution not in cs.RESOLUTIONS:
            raise HTTPException(400, "해상도 오류")
        return cs.pair_detail(store, cat[req.a], cat[req.b], hours=req.hours, resolution=req.resolution,
                              difference=req.difference, remove_daily=req.remove_daily, tz=settings.timezone)

    @app.get("/api/analysis/events")
    def corr_events(conn: Db, user: User, include_resolved: bool = False):
        """[C] 상관 변화 이벤트."""
        ids = scope_ids(conn, user)
        names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM entity")}
        sql = "SELECT * FROM corr_event" + ("" if include_resolved else " WHERE resolved_ms IS NULL") + " ORDER BY last_detected_ms DESC"
        return [dict(r) | {"entity": names.get(r["entity_id"]), "parent": names.get(r["parent_id"]),
                           "semantic_ko": SEMANTICS.get(r["semantic"], {}).get("ko", r["semantic"])}
                for r in conn.execute(sql) if ids is None or r["entity_id"] in ids]

    @app.get("/api/analysis/redundancy")
    def redundancy(conn: Db, user: User):
        return cs.redundant_pairs(conn, scope_ids(conn, user))

    @app.get("/api/analysis/gaps")
    def measurement_gaps(conn: Db, user: User):
        return cs.gaps(conn, scope_ids(conn, user))

    @app.get("/api/entities/{entity_id}/correlated")
    def entity_correlated(entity_id: str, conn: Db, user: User):
        """[A] 360° — 상관이 높은 주변 엔티티 Top 10 (최근 7일, 10분, 하루 주기 제거)."""
        ids = scope_ids(conn, user)
        if ids is not None and entity_id not in ids:
            raise HTTPException(404, "엔티티를 찾을 수 없습니다")
        return cs.correlated_with(conn, store, entity_id, ids, settings.timezone)

    @app.get("/api/timeseries/export")
    def ts_export(conn: Db, user: User, series: str, hours: float = 168, resolution: str = "10m", fmt: str = "csv"):
        """[K] 분석용 데이터셋: 공통 시간 격자에 맞춘 넓은 표 (CSV 또는 Parquet). 값은 버킷 평균, 빈칸은 비워 둠."""
        import io
        from fastapi.responses import Response
        cat = {c["id"]: c for c in cs.series_catalog(conn, scope_ids(conn, user))}
        want = [s for s in series.split(",") if s in cat]
        if not want:
            raise HTTPException(400, "내보낼 시리즈가 없습니다")
        if resolution not in cs.RESOLUTIONS:
            raise HTTPException(400, "해상도 오류")
        bucket = cs.RESOLUTIONS[resolution]
        end = now_ms() // bucket * bucket
        start = end - int(hours * 3_600_000)
        if (end - start) // bucket > cs.MAX_POINTS:
            raise HTTPException(400, "시점이 너무 많습니다. 기간을 줄이거나 해상도를 낮추세요")
        loaded = cs._load(store, [cat[s] for s in want], start, end, bucket)
        grid = list(range(start // bucket * bucket, end, bucket))
        cols = {}
        for s in loaded:
            m = {int(t): float(v) for t, v in zip(s.ts, s.values)}
            cols[s.label] = [m.get(t) for t in grid]
        users.audit(conn, user["id"], user["login"], "EXPORT", "timeseries", {"series": len(want), "hours": hours,
                                                                            "resolution": resolution, "fmt": fmt})
        if fmt == "parquet":
            import pyarrow as pa
            import pyarrow.parquet as pq
            buf = io.BytesIO()
            pq.write_table(pa.table({"ts": grid, **cols}), buf)
            return Response(buf.getvalue(), media_type="application/octet-stream",
                            headers={"Content-Disposition": 'attachment; filename="thinglens-timeseries.parquet"'})
        import csv
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["ts", "time_utc", *cols])
        from datetime import datetime, timezone
        for i, t in enumerate(grid):
            w.writerow([t, datetime.fromtimestamp(t / 1000, tz=timezone.utc).isoformat(),
                        *("" if c[i] is None else round(c[i], 6) for c in cols.values())])
        return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="thinglens-timeseries.csv"'})

    @app.get("/api/catalog/tiers")
    def tiers(conn: Db, user: User):
        where, args = scope_sql(conn, user)
        rows = conn.execute(
            "SELECT COALESCE(p.tier, 'unprofiled') tier, COUNT(*) n FROM ts_key k JOIN entity e ON e.id=k.entity_id"
            " LEFT JOIN key_profile p ON p.entity_id=k.entity_id AND p.key=k.key"
            f" WHERE e.deleted_ms IS NULL AND {where} GROUP BY 1", args)
        return {r["tier"]: r["n"] for r in rows}

    _mount_web(app, settings)
    return app


def _mount_web(app: FastAPI, settings: Settings) -> None:
    """빌드된 웹 화면(frontend/dist)을 같은 서버에서 제공 — 사내망 단일 배포용. /api 외 경로는 index.html."""
    web_dir = settings.web_dir
    if not web_dir or not os.path.isfile(os.path.join(web_dir, "index.html")):
        return
    root = os.path.realpath(web_dir)

    @app.get("/{path:path}", include_in_schema=False)
    def web(path: str):
        if path.startswith("api/"):
            raise HTTPException(404, "not found")
        target = os.path.realpath(os.path.join(root, path))
        if path and target.startswith(root + os.sep) and os.path.isfile(target):
            return FileResponse(target)
        return FileResponse(os.path.join(root, "index.html"))


def _key_extra(conn, entity_id, key) -> dict:
    a = conn.execute("SELECT data_type, semantic, unit, unit_source, confidence, status, evidence_json"
                     " FROM key_analysis WHERE entity_id=? AND source='TS' AND key=?", (entity_id, key)).fetchone()
    s = conn.execute("SELECT score FROM quality_score WHERE entity_id=? AND key=?", (entity_id, key)).fetchone()
    f = conn.execute("SELECT check_type, severity, message FROM quality_finding WHERE entity_id=? AND key=?"
                     " AND resolved_ms IS NULL", (entity_id, key)).fetchall()
    return {
        "data_type": a["data_type"] if a else None, "semantic": a["semantic"] if a else None,
        "unit": a["unit"] if a else None, "unit_source": a["unit_source"] if a else None,
        "confidence": a["confidence"] if a else None, "semantic_status": a["status"] if a else None,
        "evidence": loads(a["evidence_json"]) if a else [],
        "quality_score": s["score"] if s else None,
        "findings": [{"check": r["check_type"], "check_ko": CHECK_KO.get(r["check_type"]), "severity": r["severity"],
                      "message": r["message"]} for r in f],
    }


def _user_out(u) -> dict:
    return {"id": u["id"], "login": u["login"], "role": u["role"],
            "customer_ids": json.loads(u["customer_ids"] or "[]"), "active": bool(u["active"])}


def _entity_out(r) -> dict:
    return {k: r[k] for k in ("id", "entity_type", "name", "label", "profile", "owner_id", "owner_name",
                              "created_time", "first_seen_ms", "last_seen_ms", "detail_synced_ms",
                              "profile_synced_ms")} | {"active": None if r["active"] is None else bool(r["active"])}
