"""속성 정합성 + 표준 키 이름 제안 (계획서 §5.2, Phase 4, [L]).

저장된 속성·키·관계로만 계산하는 순수 함수 — TB 요청 없음.

이슈 종류
  INHERIT_MISMATCH : 같은 키의 값이 가장 가까운 상위(같은 키를 가진 조상)와 다름 (경고)
  POINTS_ELSEWHERE : 속성 값이 자기 계층 밖 다른 에셋의 이름을 가리킴 (경고) — 관계·속성 중 하나가 틀렸을 가능성
  MISSING_KEY      : 같은 프로파일 대부분(기준 80%)이 가진 속성·텔레메트리 키가 없음 (참고)
  COORD_FAR        : 좌표가 상위 에셋에서 기준 거리보다 멀거나, 형제들보다 유독 멂 (경고)
  COORD_INVALID    : 좌표 범위 밖 또는 (0, 0) (경고)
  INACTIVE         : TB 비활성이고 최근 데이터도 없음 (참고)
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .semantics.dictionary import SEMANTICS
from .semantics.infer import tokenize
from .topology import Topology

ISSUE_KO = {
    "INHERIT_MISMATCH": "상위와 속성 불일치", "POINTS_ELSEWHERE": "다른 에셋을 가리킴", "MISSING_KEY": "키 누락",
    "COORD_FAR": "좌표 거리 이상", "COORD_INVALID": "좌표 오류", "INACTIVE": "장기 미통신",
}

DEFAULT_RULES = {
    "inherit_keys": ["location", "site", "zone", "building", "floor", "area"],  # 조상과 값이 같아야 하는 속성
    "coverage_threshold": 0.8,      # 프로파일 내 보유율이 이 이상인 키는 '필수'로 간주
    "coverage_min_entities": 3,     # 프로파일 엔티티가 이보다 적으면 누락 판단 안 함
    "coord_max_km": 5.0,            # 상위 에셋과의 최대 거리
    "inactive_days": 7,             # 이보다 오래 데이터·활동이 없으면 장기 미통신
}

LAT_KEYS = {"latitude", "lat"}
LON_KEYS = {"longitude", "lon", "lng", "long"}
DAY_MS = 86_400_000


@dataclass
class Issue:
    type: str
    severity: str
    entity_id: str
    message: str
    key: str | None = None
    detail: dict = field(default_factory=dict)


def _norm(v) -> str:
    return re.sub(r"\s+", " ", str(v).strip().lower()) if v is not None else ""


# --------------------------------------------------------------------------- #
# 상속 일치 + 다른 에셋을 가리키는 값
# --------------------------------------------------------------------------- #
def inheritance_issues(topo: Topology, attrs: dict[str, dict[str, object]], inherit_keys: list[str]) -> list[Issue]:
    """attrs: entity_id -> {key: value} (모든 스코프를 합친 값; 키가 겹치면 SERVER 우선으로 넣어 줄 것)."""
    keys = {k.lower() for k in inherit_keys}
    asset_by_name: dict[str, list[str]] = defaultdict(list)
    for nid, n in topo.nodes.items():
        if n["entity_type"] == "ASSET" and n.get("name"):
            asset_by_name[_norm(n["name"])].append(nid)
    out: list[Issue] = []
    for nid, a in attrs.items():
        if nid not in topo.nodes:
            continue
        name = topo.nodes[nid]["name"]
        ancestors = topo.path_to_root(nid)  # [루트 … 부모]
        anc_set = set(ancestors)
        anc_names = {_norm(topo.nodes[x]["name"]) for x in ancestors}
        for key, val in a.items():
            if key.lower() not in keys or val in (None, ""):
                continue
            nv = _norm(val)
            # 1) 가장 가까운 조상 중 같은 키를 가진 쪽과 비교
            ref = next((x for x in reversed(ancestors) if key in attrs.get(x, {})), None)
            mismatch = ref is not None and _norm(attrs[ref][key]) != nv
            # 2) 값이 계층 밖 다른 에셋 이름과 같음
            others = [x for x in asset_by_name.get(nv, []) if x not in anc_set and x != nid]
            elsewhere = bool(others) and nv not in anc_names
            if not (mismatch or elsewhere):
                continue
            parent_txt = f"상위 {topo.nodes[ref]['name']} 의 값 '{attrs[ref][key]}'" if mismatch else ""
            other_txt = f"계층 밖 에셋 {topo.nodes[others[0]]['name']}" if elsewhere else ""
            if mismatch and elsewhere:
                msg = f"{name} 의 {key}='{val}' 이(가) {parent_txt} 와 다르고, {other_txt} 을(를) 가리킵니다"
            elif mismatch:
                msg = f"{name} 의 {key}='{val}' 이(가) {parent_txt} 와 다릅니다"
            else:
                msg = f"{name} 의 {key}='{val}' 이(가) 자기 계층이 아닌 {other_txt} 을(를) 가리킵니다"
            out.append(Issue("POINTS_ELSEWHERE" if elsewhere else "INHERIT_MISMATCH", "warning", nid, msg, key,
                             {"value": val, "ancestor": ref, "ancestor_value": attrs[ref][key] if ref else None,
                              "points_to": others[:3]}))
    return out


# --------------------------------------------------------------------------- #
# 프로파일 보유율 → 템플릿 + 누락
# --------------------------------------------------------------------------- #
def profile_templates(members: dict[str, list[str]], keys_of: dict[str, set[str]], threshold: float,
                      min_entities: int) -> dict[str, list[dict]]:
    """members: profile -> [entity_id], keys_of: entity_id -> {"ATTR:SERVER_SCOPE.location", "TS:temperature", …}
    반환: profile -> [{key, have, total, coverage, required}] (보유율 내림차순)"""
    out = {}
    for prof, ids in members.items():
        cnt = Counter(k for i in ids for k in keys_of.get(i, set()))
        n = len(ids)
        out[prof] = sorted(({"key": k, "have": c, "total": n, "coverage": round(c / n, 3),
                             "required": n >= min_entities and c / n >= threshold} for k, c in cnt.items()),
                           key=lambda r: (-r["coverage"], r["key"]))
    return out


def missing_key_issues(templates: dict[str, list[dict]], members: dict[str, list[str]],
                       keys_of: dict[str, set[str]], names: dict[str, str],
                       semantic_of: dict[tuple[str, str], str] | None = None) -> list[Issue]:
    """semantic_of: (entity_id, ts_key) -> 의미. 같은 의미의 다른 이름 키가 있으면 '누락'이 아니라
    이름 문제이므로 여기서 보고하지 않는다 (표준 키 이름 제안에서 다룸)."""
    semantic_of = semantic_of or {}
    sems_by_entity: dict[str, set[str]] = defaultdict(set)
    for (eid, _), sem in semantic_of.items():
        sems_by_entity[eid].add(sem)
    out = []
    for prof, rows in templates.items():
        for r in rows:
            if not r["required"] or r["have"] == r["total"]:
                continue
            kind0, k0 = r["key"].split(":", 1)
            members_sems = Counter(semantic_of.get((i, k0)) for i in members[prof] if kind0 == "TS")
            members_sems.pop(None, None)
            key_sem = members_sems.most_common(1)[0][0] if members_sems else None
            for i in members[prof]:
                if r["key"] not in keys_of.get(i, set()):
                    kind, k = r["key"].split(":", 1)
                    if key_sem and key_sem in sems_by_entity.get(i, set()):
                        continue  # 같은 의미를 다른 이름으로 측정 중
                    what = "텔레메트리 키" if kind == "TS" else "속성"
                    out.append(Issue("MISSING_KEY", "info", i,
                                     f"{names.get(i, i)} 에 {what} {k} 이(가) 없습니다 (같은 프로파일 {prof.split(':', 1)[-1]} 의 {r['have']}/{r['total']}개가 보유)",
                                     k, {"kind": kind, "profile": prof, "coverage": r["coverage"]}))
    return out


# --------------------------------------------------------------------------- #
# 좌표
# --------------------------------------------------------------------------- #
def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def extract_coords(attrs: dict[str, object]) -> tuple[float, float] | None | str:
    lat = lon = None
    for k, v in attrs.items():
        kl = k.lower()
        try:
            if kl in LAT_KEYS:
                lat = float(v)
            elif kl in LON_KEYS:
                lon = float(v)
        except (TypeError, ValueError):
            return "invalid"
    if lat is None or lon is None:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return "invalid"
    return (lat, lon)


def coordinate_issues(topo: Topology, attrs: dict[str, dict[str, object]], max_km: float) -> list[Issue]:
    coords = {nid: extract_coords(a) for nid, a in attrs.items() if nid in topo.nodes}
    out = []
    for nid, c in coords.items():
        if c == "invalid":
            out.append(Issue("COORD_INVALID", "warning", nid, f"{topo.nodes[nid]['name']} 의 좌표 값이 올바르지 않습니다",
                             None, {"attrs": {k: v for k, v in attrs[nid].items()
                                              if k.lower() in LAT_KEYS | LON_KEYS}}))
    for parent, kids in topo.children.items():
        pc = coords.get(parent)
        if not isinstance(pc, tuple):
            continue
        dist = {k: haversine_km(pc, coords[k]) for k in set(kids) if isinstance(coords.get(k), tuple)}
        if not dist:
            continue
        med = sorted(dist.values())[len(dist) // 2]
        for k, d in dist.items():
            far = d > max_km
            outlier = len(dist) >= 3 and d > 0.5 and d > 3 * max(med, 0.05)
            if far or outlier:
                why = f"기준 {max_km:g}km 초과" if far else f"형제 중앙값 {med:.2f}km 의 3배 이상"
                out.append(Issue("COORD_FAR", "warning", k,
                                 f"{topo.nodes[k]['name']} 이(가) 상위 {topo.nodes[parent]['name']} 에서 {d:.2f}km 떨어져 있습니다 ({why})",
                                 None, {"distance_km": round(d, 3), "parent": parent, "sibling_median_km": round(med, 3)}))
    return out


# --------------------------------------------------------------------------- #
# 장기 미통신
# --------------------------------------------------------------------------- #
def inactivity_issues(devices: dict[str, dict], attrs: dict[str, dict[str, object]], last_data_ts: dict[str, int],
                      now_ms: int, days: float) -> list[Issue]:
    """TB 'active' 가 false 여도 REST·게이트웨이로 데이터가 들어오는 장비가 많으므로, 최근 데이터가 있으면 활성으로 본다."""
    out = []
    limit = now_ms - days * DAY_MS
    for nid, e in devices.items():
        a = attrs.get(nid, {})
        last_act = a.get("lastActivityTime")
        try:
            last_act = int(last_act) if last_act not in (None, "", 0) else None
        except (TypeError, ValueError):
            last_act = None
        last = max(x for x in (last_act, last_data_ts.get(nid)) if x is not None) if (last_act or last_data_ts.get(nid)) else None
        if last is not None and last >= limit:
            continue
        if str(a.get("active", "")).lower() == "true":
            continue
        when = "활동·데이터 기록 없음" if last is None else f"마지막 활동·데이터 {int((now_ms - last) / DAY_MS)}일 전"
        out.append(Issue("INACTIVE", "info", nid, f"{e['name']} 은(는) {days:g}일 넘게 통신하지 않았습니다 ({when})",
                         None, {"last_ms": last}))
    return out


# --------------------------------------------------------------------------- #
# [L] 표준 키 이름 제안
# --------------------------------------------------------------------------- #
ATTR_ABBREV = {"loc": "location", "addr": "address", "fw": "firmware", "ver": "version", "sn": "serial",
               "serialnumber": "serial", "fwversion": "firmware", "installdate": "installdate"}


def renames_for(members: list[dict], target: str) -> list[dict]:
    """표준 이름(target)과 다른 키를 쓰는 모든 구성원 → 변경 목록. 사용자가 표준 이름을 바꾸면 다시 계산한다."""
    return [{"entity_id": m["entity_id"], "from": m["key"], "to": target, **({"scope": m["scope"]} if "scope" in m else {})}
            for m in members if m["key"] != target]


def _snake(key: str) -> str:
    return "_".join(tokenize(key))


def naming_proposals(ts_rows: list[dict], attr_rows: list[dict]) -> list[dict]:
    """
    ts_rows  : [{entity_id, profile, key, semantic, unit, status}] (status AUTO/CONFIRMED 만 사용)
    attr_rows: [{entity_id, profile, scope, key}]
    같은 의미(텔레메트리) 또는 같은 정규화 이름(속성)인데 키 이름이 여러 개면 표준 이름 1개를 제안한다.
    표준 이름 = 가장 많은 엔티티가 쓰는 이름 (동률이면 snake_case 이고 짧은 것), 단위 = 가장 흔한 단위.
    """
    out = []
    by_sem: dict[str, list[dict]] = defaultdict(list)
    for r in ts_rows:
        if r["status"] in ("AUTO", "CONFIRMED") and r["semantic"] not in (None, "unknown"):
            by_sem[r["semantic"]].append(r)
    for sem, rows in by_sem.items():
        names = Counter(r["key"] for r in rows)
        if len(names) < 2:
            continue
        best = sorted(names, key=lambda k: (-names[k], k != _snake(k), len(k), k))[0]
        units = Counter(r["unit"] for r in rows if r["unit"])
        variants = []
        for k, n in names.most_common():
            vr = [r for r in rows if r["key"] == k]
            variants.append({"key": k, "entities": n, "profiles": sorted({r["profile"] or "(없음)" for r in vr}),
                             "units": sorted({r["unit"] for r in vr if r["unit"]})})
        members = [{"entity_id": r["entity_id"], "key": r["key"]} for r in rows]
        out.append({"id": f"TS:{sem}", "kind": "TS", "semantic": sem, "label": SEMANTICS.get(sem, {}).get("ko", sem),
                    "proposed_key": best, "proposed_unit": units.most_common(1)[0][0] if units else None,
                    "unit_mixed": len(units) > 1, "variants": variants, "members": members,
                    "renames": renames_for(members, best)})
    by_norm: dict[str, list[dict]] = defaultdict(list)
    for r in attr_rows:
        c = re.sub(r"[^0-9a-z]", "", r["key"].lower())
        by_norm[ATTR_ABBREV.get(c, c)].append(r)
    for norm, rows in by_norm.items():
        names = Counter(r["key"] for r in rows)
        if len(names) < 2:
            continue
        best = sorted(names, key=lambda k: (-names[k], len(k), k))[0]
        variants = [{"key": k, "entities": n, "profiles": sorted({r["profile"] or "(없음)" for r in rows if r["key"] == k}),
                     "scopes": sorted({r["scope"] for r in rows if r["key"] == k})} for k, n in names.most_common()]
        members = [{"entity_id": r["entity_id"], "key": r["key"], "scope": r["scope"]} for r in rows]
        out.append({"id": f"ATTR:{norm}", "kind": "ATTR", "semantic": None, "label": f"속성 {norm}",
                    "proposed_key": best, "proposed_unit": None, "unit_mixed": False, "variants": variants,
                    "members": members, "renames": renames_for(members, best)})
    out.sort(key=lambda p: (-len(p["renames"]), p["id"]))
    return out
