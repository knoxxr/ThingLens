# ThingLens 백엔드 (Phase 1–5)

ThingsBoard를 **저부하로 천천히** 읽어 로컬 DB(SQLite)에 메타데이터를 쌓고, REST API로 제공합니다.

```
┌──────────────────────┐   읽기 전용·저속   ┌─────────────┐
│ thinglens scheduler  │ ─────────────────▶ │ ThingsBoard │
│  (백그라운드 워커)    │                    └─────────────┘
└──────────┬───────────┘
           │ 쓰기                SQLite (WAL, 두 프로세스 공유)
           ▼
     data/thinglens.db ◀────── 읽기 ────── thinglens api (REST)
```

## Phase 1 구현 범위

| 기능 | 내용 | 코드 |
|---|---|---|
| TB 클라이언트 | 읽기 전용(쓰기 API 호출 차단), JWT 로그인·갱신, 429/5xx 재시도(Retry-After), 요청 로그 | `tb/client.py` |
| CE/PE 흡수 | 엔티티 목록: PE `/api/deviceInfos/all` → CE `/api/tenant/deviceInfos` → `entitiesQuery` 순 자동 선택, 소유 고객 정규화 | `tb/adapter.py` |
| 저부하 제어 | 토큰 버킷 + AIMD(지연 2배·429·5xx 시 절반), 서킷 브레이커(연속 5회 실패 → 10분 정지), 시간대별 예산 | `tb/ratelimit.py`, `scheduler/budget.py` |
| 작업 큐 | SQLite 우선순위 큐, 중복 방지, 지수 백오프 재시도(5회), 재시작 시 이어서 수행 | `scheduler/queue.py` |
| 수집 분할 계획 | 보고 주기 등급별 구간·키 묶음, 요청당 원시값 상한(기본 5만) | `scheduler/planner.py` |
| 메타데이터 동기화 | 고객(하위 고객 포함)·디바이스·에셋·관계·속성(3개 스코프)·텔레메트리 키 | `sync/handlers.py` |
| 보고 주기 측정 | 키당 최근 원시값 20개(1일 → 30일)로 주기·등급 산정 | `sync/handlers.py` |
| **[I] 변경 이력** | 엔티티 추가·삭제·이름/라벨/프로파일/소유자 변경, 관계·속성·키 추가/삭제/변경 | `sync/handlers.py` |
| **[D] 접근 제어** | 로그인(scrypt), 역할(ADMIN/ANALYST/CUSTOMER_VIEWER), 고객(+하위 고객) 범위 필터, 감사 로그 | `auth/users.py`, `api/app.py` |

웹 화면은 `frontend/`(사용법 `frontend/README.md`). `THINGLENS_WEB_DIR`를 지정하면 API 서버가 화면도 함께 제공합니다.

## Phase 2 구현 범위 — 데이터 종류·의미 추론 + 데이터 품질

| 기능 | 내용 | 코드 |
|---|---|---|
| 저부하 샘플·범위 수집 | 키당 최근·1일 전·7일 전 원시값(각 최대 60개) + **구간 1개짜리** MIN·MAX·COUNT (창은 키당 원시값 1만 개 이내) | `sync/analysis.py`, `tb/adapter.py` |
| 데이터 종류 추론 | 연속 수치·누적 카운터·이진·범주형·타임스탬프·JSON·텍스트. 카운터는 '장기 평균 증가율 ≈ 국소 증가율'까지 확인 (느린 파형 오판 방지) | `semantics/infer.py` |
| 의미 추론 | 의미 사전(한/영 32종) × 키 이름·단위 접미사·값 범위·데이터 종류·프로파일 이름 점수화 → 의미·단위·신뢰도·근거. 0.7 이상 자동, 미만은 검토 대기 | `semantics/dictionary.py`, `semantics/infer.py` |
| 사용자 확정 | (프로파일, 키) 또는 키 이름 전체에 의미·단위 확정 → 해당 엔티티만 즉시 재분석 (TB 요청 없음) | `api/app.py` |
| 속성 역할 | 위치·식별·버전·설정·상태·관리 정보, 정적/동적 (변경 이력 기반) | `semantics/infer.py` |
| **[B] 품질 점검** | 데이터 없음·보고 중단·값 고정·값 변화 없음·물리 범위 이탈·급격한 튐·수신률 저하·미래 타임스탬프·카운터 리셋·숫자/문자 혼재 → 키·엔티티 점수(100점) | `quality/checks.py` |
| 일일 품질 점검 | 매일 최근 샘플 + 24시간 범위만 새로 받아 재점검, 해소된 문제는 자동 종료 | `sync/handlers.py` |

수집 일정: 키 분석은 주 1회(또는 키가 바뀌면), 품질 점검은 매일. 엔티티당 키 분석 약 10건, 품질 점검 약 4~7건의 TB 요청.

실제 TB(CE 4.3.1 + Cassandra) 시드 데이터 결과: 키 31개 **데이터 종류 100%, 의미 자동 판정 100%** (LLM 없음),
값 고정·드문 범위 이탈·데이터 없음 센서 모두 검출, 정상 센서 오탐 0, 엔티티 25개에 TB 요청 238건.

## Phase 3 구현 범위 — 관계 구조 분석 + 엔티티 360°

| 기능 | 내용 | 코드 |
|---|---|---|
| 관계 구조 분석 | 계층 관계(기본 `Contains`) 기준 트리, 경로, 하위 엔티티, 연결 묶음, 통계 — 저장된 데이터로만 계산 (TB 요청 없음) | `topology.py` |
| 구조 이슈 8종 | 관계 없음·계층 밖·부모 여럿·순환(심각)·빈 에셋·과도한 깊이·소유 고객 불일치(하위 고객은 정상)·[PE] 그룹 불일치 | `topology.py` |
| [PE] 엔티티 그룹 | 디바이스·에셋 그룹과 구성원 수집 ('All' 제외). CE면 첫 요청 404 후 즉시 건너뜀 | `tb/adapter.py`, `sync/handlers.py` |
| **[A] 엔티티 360°** | 루트까지 경로, 형제(측정 의미·품질), 하위 요약(직속 자식·평균 품질·문제), 구조 이슈, 그룹, 템플릿 요약 문장, 형제 대비 빠진 측정 | `api/app.py` |

모든 구조 분석은 사용자의 고객 범위 안 엔티티로만 그래프를 만들어 계산한다 (범위 밖으로 이어지는 관계는 보이지 않음).
실제 TB 시드: 그래프 응답 8ms, 360° 응답 7ms (기준 2초), 누락 관계 시나리오(TS-X1·OLD-1) 검출.

## Phase 4 구현 범위 — 속성 정합성 + [L] 표준 키 이름 제안

| 기능 | 내용 | 코드 |
|---|---|---|
| 상위와 속성 불일치 | 검사 대상 키(기본 location·site·zone·building·floor·area)를 같은 키를 가진 가장 가까운 조상과 비교 (대소문자·공백 무시) | `consistency.py` |
| 다른 에셋을 가리킴 | 속성 값이 자기 계층 밖 에셋 이름과 같음 → 관계나 속성 중 하나가 틀렸을 가능성 | `consistency.py` |
| 키 누락 · 프로파일 템플릿 | 프로파일별 키 보유율, 기준(80%) 이상은 '필수' — 없는 엔티티를 표시. **같은 의미를 다른 이름으로 측정 중이면 누락이 아님** (이름 문제로 분리) | `consistency.py` |
| 좌표 거리 이상·좌표 오류 | 상위 에셋과의 거리(기준 5km) 또는 형제 중앙값의 3배 초과, 범위 밖·(0,0) 좌표 | `consistency.py` |
| 장기 미통신 | TB 비활성이고 최근 활동·데이터도 7일 넘게 없음 (REST·게이트웨이로 데이터가 오면 활성으로 봄) | `consistency.py` |
| **[L] 표준 키 이름** | 같은 의미 텔레메트리 키·같은 이름의 변형 속성 키(대소문자·약어) → 가장 많이 쓰는 이름 제안. 사용자가 이름·단위를 고쳐 채택·보류, 변경 목록 CSV | `consistency.py`, `api/app.py` |
| 규칙 설정 | 위 기준값과 검사 대상 키를 관리자가 화면에서 변경 (감사 기록) | `api/app.py` |
| 내보내기 | 정합성 이슈 CSV, 채택한 키 이름 변경 목록 CSV (엑셀용 UTF-8 BOM, 감사 기록) | `api/app.py` |

ThingLens 는 TB를 바꾸지 않는다 — 변경 목록을 내보내 사람이 검토 후 TB에서 적용 (Phase 6 [G]에서 TB 가져오기 형식으로 확장).
실제 TB 시드 결과: TS-A5 의 location='Line-B'(Line-A 소속) 검출, 상속 불일치 오탐 0, TS-X1·OLD-1 의 location 누락 검출, temp·Temperature_C → temperature 제안.

## Phase 5 구현 범위 — 텔레메트리 상관 + [C] 상관 변화 + [F] 중복·공백 + [K] 데이터셋

| 기능 | 내용 | 코드 |
|---|---|---|
| 시계열 캐시 | 1분 집계(합·최소·최대·개수·마지막 값) Parquet `ts/1m/<엔티티>/<키>/<YYYYMM>.parquet`, 1초 키는 원시값도 48시간 보관 (`ts/raw/`). 조회는 DuckDB(개수 가중 평균) | `tsstore.py` |
| 증분 수집 | 키별 워터마크(분 경계)부터 오래된 순(ASC)으로 요청, 응답이 상한에 닿으면 마지막 분 경계부터 이어서. 작업당 요청 예산을 넘으면 이어받기 작업을 큐에 넣음 (낮은 우선순위) | `sync/timeseries.py` |
| 상관 분석 | 공통 격자 정렬(불규칙 키는 직전 값 유지, 짧은 결측 보간, 누적 카운터는 증가량), 피어슨·스피어먼, 하루 주기 제거·차분, 차분 기준 유의성 + BH 보정, 차분 기준 지연 상관, 계층 군집 순서, 형제 이탈 | `correlation.py`, `corr_service.py` |
| [C] 상관 변화 | 하루 1회(주기 마무리 후). 같은 상위·같은 의미 시리즈 쌍마다 평소 상관(기준 기간 하루별 상관의 중앙값) ≥0.7 인데 최근 24시간에 0.4 이상 떨어지면 깨짐. 한 센서 대부분 쌍이 깨지면 단독 이탈, 묶음 대부분이면 묶음 변화. 다시 붙으면 자동 해소 | `corr_service.py` |
| [F] 중복·공백 | 중복: 1분 값 기준 잔차 비율 ≤5% (10분 평균은 잡음을 가려 같은 공간 센서가 모두 같아 보임). 공백: 같은 상위·같은 프로파일 형제 60% 이상이 측정하는 의미가 없음 | `corr_service.py` |
| [K] 데이터셋 | 선택 시리즈를 공통 격자 넓은 표로 CSV(엑셀용 BOM)·Parquet 내보내기, 감사 기록 | `api/app.py` |
| [A] 360° Top 10 | 같은 상위 아래 시리즈 중 최근 7일(10분, 하루 주기 제거) 상관이 큰 것 | `corr_service.py` |

배터리·신호 세기·좌표·가동 시간 같은 **장치 상태 값**은 상관 변화·중복·360°·에셋 단위 분석 기본값에서 뺍니다 (모든 센서가 비슷하게 줄어 상관 상위를 덮음). 직접 고르면 분석할 수 있습니다.
분석은 모두 로컬 캐시로 하며 TB에 요청하지 않습니다. 실제 TB 시드 결과: TS-A3 단독 이탈 검출(평소 0.86 → 최근 0.34), PUMP-A1 p1_out 5초 지연(1초 해상도), 중복 TS-A1·TS-A5, TS-A5 배터리 공백.

### 변경 감지 지연 (저부하를 위한 절충)

| 변경 종류 | 감지 시점 |
|---|---|
| 엔티티 추가·삭제, 이름·라벨·프로파일·소유자 | 매 주기 (기본 6시간) |
| 관계·속성·텔레메트리 키 | 엔티티 버전이 바뀌었거나 상세 재확인 주기(기본 24시간) 경과 시 |
| 모든 변경 | 관리자의 '지금 동기화' (`POST /api/scheduler/sync-now`, 기본 full) 즉시 |

TB는 속성 변경이나 **다른 엔티티 쪽 관계** 변경 시 엔티티 버전을 올리지 않습니다 (TB 4.3.1에서 확인).

## 실행

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"

export THINGLENS_DB=data/thinglens.db
.venv/bin/thinglens init-db
.venv/bin/thinglens user-add admin --role ADMIN          # 비밀번호 입력
.venv/bin/thinglens scheduler &                           # 상주 워커 (TB 연결 설정이 없으면 설정될 때까지 대기)
.venv/bin/thinglens api --host 0.0.0.0 --port 8000        # REST API
```

Windows: `.venv\Scripts\thinglens ...` (같은 명령, `tzdata`는 자동 설치).

점검용: `thinglens sync-once --force --full` (주기 1회를 끝까지 실행 후 종료), `thinglens status`

### ThingsBoard 연결 설정

웹 화면 **수집 상태 → ThingsBoard 연결**에서 관리자가 주소·계정·비밀번호·TLS 검증을 입력합니다 ('연결 시험'으로 로그인 1회 확인 후 저장).
저장하면 실행 중인 워커가 재시작 없이 몇 초 안에 새 설정으로 접속하고, 로그인 거부로 멈춰 있던 작업도 바로 다시 시도합니다.

- **우선순위**: 화면 설정이 있으면 화면 설정, 없으면 환경변수 `TB_URL` · `TB_USERNAME` · `TB_PASSWORD` · `TB_VERIFY_TLS` (기존 방식 그대로 동작).
- **비밀번호 보관**: Fernet으로 암호화해 DB(`app_setting`)에 저장, 키는 `THINGLENS_SECRET_KEY_FILE`(기본 DB 디렉터리의 `thinglens.secret.key`, 처음 저장할 때 생성).
  API 서버와 워커가 **같은 키 파일**을 읽어야 합니다. DB만 다른 서버로 옮기면 비밀번호를 다시 입력해야 하며, 키 파일은 DB 백업과 따로 보관하세요.
  비밀번호는 API 응답·감사 로그에 나오지 않습니다 (설정 여부·변경 여부만).
- **연결 시험**은 재시도하지 않습니다 — 잘못된 비밀번호로 반복 로그인하면 TB가 계정을 잠글 수 있기 때문.
  실패 시에는 상태(HTTP 코드·연결 불가·시간 초과)만 보여 주고 상대 서버의 응답 본문은 돌려주지 않습니다.
- **저장된 비밀번호 재사용 제한**: 비밀번호 칸을 비우면 저장된 비밀번호를 쓰지만, **주소를 바꾸거나 TLS 인증서 검증을 끌 때는 다시 입력**해야 합니다
  (관리자 화면에서 저장된 비밀번호를 다른 서버나 가로챌 수 있는 연결로 보내는 것을 막음). 연결 시험·저장 모두 같은 규칙.
- 이미 데이터를 모은 DB에서 **다른 ThingsBoard**로 주소를 바꾸면 데이터가 섞입니다 (화면에서 경고). 새 TB는 새 `THINGLENS_DB`로 실행하세요.
- 사내 CA 인증서(`TB_CA_BUNDLE`)와 시간 초과(`TB_TIMEOUT_S`)는 환경변수로만 설정합니다.

### 주요 설정 (환경변수)

| 변수 | 기본값 | 설명 |
|---|---|---|
| `THINGLENS_RATE_MAX` | 2.0 | TB 요청 상한 (req/s), 시간대 계수를 곱해 적용 |
| `THINGLENS_RATE_WINDOWS` | 야간(01–06) 1.0, 평일 업무(08–19) 0.2 | JSON 목록 `[{"name","days","start","end","factor"}]` |
| `THINGLENS_RATE_DEFAULT_FACTOR` | 0.5 | 어느 창에도 안 맞을 때 계수 |
| `THINGLENS_POINTS_PER_TOKEN` | 10000 | 요청 무게: 원시값 이만큼을 읽는 요청 = 가벼운 요청 1건 분량 (작을수록 TB에 더 부드럽게) |
| `THINGLENS_AUTH_HOLD_MIN` | 30 | TB 로그인 거부 시 요청을 멈추는 시간 (연동 계정 잠김 방지) |
| `THINGLENS_TZ` | Asia/Seoul | 시간대 창 기준 |
| `THINGLENS_META_SYNC_INTERVAL_H` | 6 | 엔티티 목록 동기화 주기 |
| `THINGLENS_DETAIL_SYNC_INTERVAL_H` | 24 | 관계·속성·키 재확인 주기 |
| `THINGLENS_PROFILE_INTERVAL_D` | 7 | 키 분석(샘플 3개 창 + 7일 범위) 주기 |
| `THINGLENS_QUALITY_INTERVAL_H` | 24 | 품질 점검(최근 샘플 + 24시간 범위) 주기 |
| `THINGLENS_SAMPLE_POINTS` | 60 | 창당 키별 원시값 수 |
| `TB_URL` / `TB_USERNAME` / `TB_PASSWORD` | localhost:8080 / - / - | TB 접속 (화면에서 저장한 설정이 있으면 그것이 우선) |
| `TB_CA_BUNDLE` / `TB_VERIFY_TLS` | - / true | 사내 인증서 (검증을 끄면 CA 묶음도 쓰지 않음) |
| `THINGLENS_SECRET_KEY_FILE` | DB 디렉터리/`thinglens.secret.key` | 화면에서 입력한 TB 비밀번호 암호화 키 (API·워커 공용) |
| `THINGLENS_WEB_DIR` | - | 빌드된 웹 화면 경로 (`frontend/dist`). 지정 시 `/` 에서 화면 제공 |
| `THINGLENS_HIERARCHY_RELATIONS` | Contains | 계층으로 볼 관계 유형 (쉼표 구분) |
| `THINGLENS_MAX_HIERARCHY_DEPTH` | 6 | 이보다 깊으면 '과도한 깊이' 참고 이슈 |
| `THINGLENS_TS_ROOT` | data/ts | 시계열 캐시 디렉터리 (무기한 보존 — 용량은 계획서 §3.7) |
| `THINGLENS_BACKFILL_DAYS_HIGH` / `_OTHER` | 7 / 30 | 처음 수집할 때 과거 기간 (1초 키 / 나머지) |
| `THINGLENS_RAW_RETENTION_H` | 48 | 1초 키 원시값 보존 시간 (0 = 저장 안 함) |
| `THINGLENS_TS_SYNC_INTERVAL_H` | 6 | 시계열 증분 수집 주기 |
| `THINGLENS_TS_REQUESTS_PER_TASK` | 40 | 작업 1개가 TB에 보내는 최대 요청 수 |
| `THINGLENS_CORR_BASELINE_DAYS` / `_CURRENT_HOURS` | 14 / 24 | 상관 변화: 기준 기간 / 비교할 최근 기간 |

TB 부하 검토(요청 종류·실측·500대 추정·안전장치): [`docs/tb-load-review.md`](../docs/tb-load-review.md).
수집 워커는 DB당 하나만 실행됩니다 (`scheduler` 실행 중에는 `sync-once` 가 거부됨).

수집 관련 설정은 **워커(`thinglens scheduler`) 프로세스의 환경변수**가 기준입니다. 워커가 실제 적용 중인 값을 DB에 기록하고, 화면은 그 값을 보여줍니다.

## REST API

| 메서드 | 경로 | 권한 | 설명 |
|---|---|---|---|
| POST | `/api/auth/login`, `/api/auth/logout` | - | 로그인(토큰 발급)·로그아웃 |
| GET | `/api/me` | 로그인 | 내 정보 |
| GET | `/api/scheduler` | ADMIN·ANALYST | 워커 상태, 현재 속도·시간대 창, 최근 15분 요청 수·지연·부하 오류, 큐, 최근 주기 |
| GET | `/api/scheduler/metrics?minutes=` | ADMIN·ANALYST | 분 단위 TB 요청 수·p95 지연·부하 오류 (차트용) |
| POST | `/api/scheduler/pause`, `/resume`, `/sync-now?full=` | ADMIN | 제어 (감사 기록) |
| GET/PUT | `/api/tb-connection` | 조회 ADMIN·ANALYST, 변경 ADMIN | TB 연결 설정 (비밀번호는 설정 여부만), 워커 적용 여부. PUT 의 `password` 를 비우면 유지 (감사 기록) |
| POST | `/api/tb-connection/test` | ADMIN | 입력값으로 TB 로그인 1회 + 내 정보 조회 (저장 안 함, 재시도 없음, 감사 기록) |
| GET | `/api/entities?entity_type=&q=&profile=` | 로그인(범위 적용) | 엔티티 목록 |
| GET | `/api/entities-facets` | 로그인(범위 적용) | 유형·프로파일별 엔티티 수 (필터용) |
| GET | `/api/entities/{id}` | 로그인(범위 적용) | 관계(in/out)·속성·키(보고 주기·등급) |
| GET | `/api/customers` | 로그인(범위 적용) | 고객 목록·소유 엔티티 수 |
| GET | `/api/topology?rel_types=` | 로그인(범위 적용) | 관계 그래프(노드·간선), 구조 이슈, 통계 |
| GET | `/api/topology/tree` | 로그인(범위 적용) | 계층 트리 + 계층 밖 엔티티 |
| GET | `/api/entities/{id}/overview` | 로그인(범위 적용) | [A] 엔티티 360° (정합성 이슈 포함) |
| GET | `/api/consistency` | 로그인(범위 적용) | 속성 정합성 이슈·종류별 건수·현재 규칙 |
| GET | `/api/consistency/templates` | 로그인(범위 적용) | 프로파일 템플릿 (키 보유율·필수 여부) |
| GET/PUT | `/api/consistency/rules` | 변경은 ADMIN | 정합성 규칙 |
| GET | `/api/naming/proposals` | 로그인(범위 적용) | 표준 키 이름 제안 + 결정 상태 |
| POST | `/api/naming/decisions` | ADMIN·ANALYST | 채택(이름·단위 수정 가능)·보류·결정 취소 |
| GET | `/api/consistency/export.csv?kind=issues\|renames` | 로그인(범위 적용) | CSV 내보내기 |
| GET | `/api/changes?entity_id=&change_type=&since_ms=` | 로그인(범위 적용) | 변경 이력 |
| GET | `/api/catalog/tiers` | 로그인(범위 적용) | 키 보고 주기 등급 분포 |
| GET | `/api/catalog/keys?status=&semantic=&q=` | 로그인(범위 적용) | (프로파일, 키)별 데이터 종류·의미·단위·신뢰도·근거·품질 — 검토 대기 먼저 |
| GET | `/api/catalog/semantic-groups` | 로그인(범위 적용) | 같은 의미의 키 묶음 (이름 변형 포함) |
| GET | `/api/catalog/attributes` | 로그인(범위 적용) | 속성 키 역할·정적/동적 |
| GET/POST/DELETE | `/api/catalog/rules` | 확정은 ADMIN·ANALYST | 의미 확정·취소 (감사 기록, 즉시 재분석) |
| GET | `/api/quality/summary` | 로그인(범위 적용) | 평균 점수·분포·항목별 미해결 건수·점수 낮은 엔티티 |
| GET | `/api/quality/findings?severity=&check=&entity_id=` | 로그인(범위 적용) | 품질 문제 목록 |
| GET | `/api/timeseries/series` | 로그인(범위 적용) | 분석할 수 있는 시리즈 (수집된 숫자형 텔레메트리) |
| POST | `/api/analysis/correlation` | 로그인(범위 적용) | 상관 행렬: `series` 또는 `asset_id`(+`semantics`), `hours`, `resolution`(1s·10s·1m·10m·1h), `method`, `difference`, `remove_daily` |
| POST | `/api/analysis/pair` | 로그인(범위 적용) | 두 시리즈 비교: 표준화 값, 지연 곡선 |
| GET | `/api/analysis/events?include_resolved=` | 로그인(범위 적용) | [C] 상관 변화 이벤트 |
| GET | `/api/analysis/redundancy`, `/api/analysis/gaps` | 로그인(범위 적용) | [F] 중복 센서, 측정 공백 |
| GET | `/api/entities/{id}/correlated` | 로그인(범위 적용) | [A] 360° 상관 Top 10 |
| GET | `/api/timeseries/export?series=&hours=&resolution=&fmt=csv\|parquet` | 로그인(범위 적용) | [K] 데이터셋 (감사 기록) |
| GET/POST | `/api/users` | ADMIN | 사용자 관리 |
| GET | `/api/audit` | ADMIN | 감사 로그 |

API 문서(자동): `http://<서버>:8000/docs`

## 테스트

```bash
.venv/bin/pytest -q                                  # 단위·가짜 TB 테스트 (94개)
THINGLENS_IT_TB_URL=http://localhost:8080 .venv/bin/pytest -m integration -s   # 실제 테스트 TB (deploy/test-env + 시드)
```

검증 결과 (TB CE 4.3.1 + Cassandra 4.1, 시드 데이터):
- 엔티티 25개 전체 주기 14.5초 (10 req/s), 요청 139건, 부하 오류 0
- 1초 키·불규칙 키·비활성 키·이름 변형 키 등급, 관계, 속성 모두 정답과 일치
- 스케줄러·API 별도 프로세스로 실행, TB에서 라벨·속성·관계를 바꾼 뒤 '지금 동기화' → 3건 모두 변경 이력에 기록
- Phase 5: 엔티티 13개 7일치(1초 키 6시간 포함) 수집+상관 점검 약 20초 (20 req/s 시험값), 시드 시나리오(상관 붕괴·5초 지연·중복·공백) 모두 검출, 오탐 0
