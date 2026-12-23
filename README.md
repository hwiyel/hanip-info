# 한입 정보 — Docker 자동화 글감 수집 대시보드

블로그 **‘한입 정보’**를 위해 매일 자동으로 최신 정보성 글감을 수집하고, 정적 웹 대시보드(가독성 향상 기능 포함)로 바로 확인·큐잉·내보내기할 수 있는 **단일 Docker 배포 패키지**입니다.

---

## 폴더 구조

```text
hanip-info-docker/
├── docker-compose.yml        # web(nginx:alpine) + collector(python:3.12-slim)
├── nginx.conf                # 정적 서빙 및 /data/items.json 캐시 비활성화
├── .env.example              # 포트·스케줄·Gemini API 키 설정 예시
├── README.md                 # 본 안내 문서
├── data/
│   └── items.json            # 초기 검증 시드 15건 (수집기가 주기적으로 원자적 덮어쓰기)
├── web/
│   └── index.html            # 대시보드 본체 (가독성 향상 기능 + 자동 갱신 연동)
└── collector/
    ├── Dockerfile
    ├── requirements.txt
    └── collect.py            # RSS 수집 + Gemini 선택 구조화 + 안전 폴백
```

> **참고 (RSS 소스 안내)**: 대한민국 정책브리핑 직접 RSS가 2026년 7월 1일부로 제공 중단되었기 때문에, 수집기는 `site:korea.kr`, `site:nts.go.kr`, `site:fsc.go.kr`, `site:moel.go.kr` 등 공식 도메인 검색이 포함된 **Google News Korea RSS**를 기본으로 사용합니다.

---

## 빠른 실행

```bash
cp .env.example .env
docker compose up -d --build
```

브라우저에서 `http://localhost:8080` (또는 `.env`에서 설정한 `WEB_PORT`)에 접속하면 대시보드가 열립니다.

- `GEMINI_API_KEY`를 비워 두어도 **RSS 규칙 기반 폴백 모드**로 정상 동작하며, 컨테이너가 죽지 않습니다.
- `GEMINI_API_KEY`를 넣으면 Gemini API로 각 항목의 제목·요약·타깃·키워드·태그를 스키마에 맞게 구조화합니다(확인되지 않은 수치·날짜는 `'확인 불가'` 유지).

---

## 주요 운영 명령어

### 1. 즉시 수동 갱신
```bash
docker compose exec collector python collect.py --once
```

### 2. 수집기 로그 확인
```bash
docker compose logs -f collector
```

### 3. 컨테이너 상태 / 재시작 / 중지
```bash
docker compose ps
docker compose restart
docker compose down
```

---

## 환경 변수 (`.env`)

| 변수명 | 기본값 | 설명 |
| --- | --- | --- |
| `WEB_PORT` | `8080` | 호스트 외부 노출 포트 |
| `TZ` | `Asia/Seoul` | 컨테이너 타임존 |
| `SCHEDULE_HOUR` | `7` | 매일 자동 수집 실행 시(0~23) |
| `SCHEDULE_MINUTE` | `0` | 매일 자동 수집 실행 분(0~59) |
| `RUN_ON_START` | `true` | 컨테이너 시작 시 즉시 1회 수집 여부 |
| `MAX_ITEMS_PER_CATEGORY` | `3` | 카테고리당 최대 수집 건수 (3 × 5 = 15건) |
| `GEMINI_API_KEY` | *(비움)* | 선택 사항. 입력 시 Gemini API 구조화 활성화 |
| `GEMINI_MODEL` | `gemini-2.5-flash` | 사용할 Gemini 모델명 |

---

## 트러블슈팅

1. **수집 실패 시 데이터가 사라지나요?**
   - 아니요. `collect.py`는 임시 파일 작성 후 `os.replace`로 원자적 교체를 수행하며, 수집 결과가 0건이거나 오류가 나면 기존 `./data/items.json`을 그대로 보존합니다.
2. **브라우저에서 예전 글감이 계속 보입니다.**
   - `nginx.conf`에 `/data/items.json` `Cache-Control: no-store`가 적용되어 있으며, 웹 UI의 **오늘 기준 갱신** 버튼을 누르면 `fetch('./data/items.json?ts=...')`로 즉시 최신 파일을 다시 불러옵니다.
3. **`./data` 권한 문제로 저장이 안 될 때**
   - 호스트에서 `chmod -R 755 data`로 읽기/쓰기 권한을 확인해 주세요.
4. **외부 리버스 프록시(Caddy / Nginx Proxy Manager / Cloudflare Tunnel) 연결 팁**
   - `docker-compose.yml`의 포트를 내부 전용(`127.0.0.1:${WEB_PORT:-8080}:80`)으로 바꾸고 프록시 업스트림을 `http://127.0.0.1:8080`으로 연결하면 HTTPS 환경에서 안전하게 운영할 수 있습니다.
   - `/data/items.json` 경로에 대해서는 리버스 프록시 단에서도 캐시 우회(Bypass Cache)를 설정해 두는 것을 권장합니다.
