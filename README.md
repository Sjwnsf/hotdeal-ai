# HotdealAI Web

아카라이브 식품 핫딜을 수집해 **Gemini AI 요약·단가 계산·댓글 여론 분석·식약처 영양성분 비교**를 제공하는 FastAPI 기반 웹 애플리케이션입니다.

---

## 1. 폴더 구조

```text
HotdealAI/
├── web_server.py        # FastAPI 웹 서버 (Rate Limit, 일일 AI 상한, 캐싱, REST API)
├── config.py            # .env / 환경변수 로더 (API 키 하드코딩 없음)
├── crawler.py           # 핫딜 목록 및 본문/댓글 크롤러 (arca.live 화이트리스트 SSRF 방어)
├── analyzer.py          # Gemini AI 분석, 댓글 요약, AI 시맨틱 검색 (system_instruction 분리)
├── database.py          # SQLite(WAL) DB 관리
├── nutrition.py         # 식약처 영양정보 조회
├── nutrition_db.py      # 로컬 영양성분 DB 보조 검색
├── requirements.txt     # Python 패키지 목록 (curl-cffi 포함)
├── .env.example         # 환경변수 템플릿
├── .gitignore           # .env, hotdeals.db, legacy_desktop/, 캐시 제외 규칙
├── web/
│   ├── index.html
│   └── static/
│       ├── styles.css
│       └── app.js
└── deploy/
    ├── hotdealai.service    # Ubuntu systemd 서비스 파일 (--proxy-headers 포함)
    └── nginx-ssamgoo.conf   # ssamgoo.p-e.kr(/, /Omok/, /Hotdeal/) HTTPS + Rate Limit Nginx 설정
```

---

## 2. 로컬 실행 방법

1. 패키지 설치:
   ```bash
   pip install -r requirements.txt
   ```
2. `.env` 파일 확인 (`.env.example` 참고):
   ```ini
   GEMINI_API_KEY=your_gemini_api_key_here
   GEMINI_MODEL=gemini-3.5-flash-lite
   FOOD_NUTRITION_API_KEY=your_food_nutrition_api_key_here
   APP_ENV=production
   HOST=127.0.0.1
   PORT=8000
   ROOT_PATH=
   DAILY_AI_LIMIT=200
   ALLOWED_ORIGINS=https://ssamgoo.p-e.kr,http://127.0.0.1:8000,http://localhost:8000
   ```
3. 서버 실행:
   ```bash
   python web_server.py
   ```
   브라우저에서 `http://127.0.0.1:8000/` 접속 시 별도 로그인 없이 바로 핫딜 목록 조회·크롤링·AI 분석·AI 검색을 이용할 수 있습니다.

---

## 3. 보안 설정 요약

- **서버 전체 일일 AI 호출 상한 (`DAILY_AI_LIMIT`, 기본값 200회)**: 자정 기준 하루 동안 Gemini AI 호출 총합이 한도를 초과하면 추가 AI 호출을 `429`로 차단합니다.
- **DB 삭제 API 외부 차단**: `DELETE /api/deals`, `POST /api/deals/delete`, `DELETE /api/deals/ended`, `DELETE /api/deals/older-than/{days}`는 서버 로컬(`127.0.0.1`) 직접 호출만 허용하며 외부 IP 및 프록시 경유 요청은 `403`으로 차단합니다(웹 UI에서도 삭제 메뉴 숨김).
- **이중 Rate Limiting & 중복 호출 방지**:
  - FastAPI IP 슬라이딩 윈도우 제한: 크롤링 `2회/분`, 단건 분석·AI 검색·댓글 요약 `10회/분`, 일괄 분석 `2회/10분`, 쓰기 `30회/분` (`127.0.0.1` 신뢰 프록시 경유 시에만 `X-Real-IP` 신뢰).
  - 단건 분석 기본 캐시 반환 + 강제 재분석 10분 쿨다운 + 동시 실행(`in_flight`) 락, 배치 분석 중복 ID 제거·미분석 전용 필터, AI 검색 5분 TTL 캐시(최대 100건), 댓글 요약 5분 쿨다운 적용.
- **운영 보안**: `APP_ENV=production`일 때 `/docs`, `/redoc`, `/openapi.json` 자동 비활성화, 500 예외는 서버 로그에만 마스킹 기록 후 클라이언트에는 일반 메시지만 반환, `/api/health`는 `{"status":"ok"}`만 반환.
- **GitHub 푸시 전 필수 확인**:
  ```bash
  git status --short
  ```
  `.env`, `hotdeals.db`, `legacy_desktop/`이 목록에 나오지 않는지 반드시 확인한 뒤 커밋·푸시하세요.

---

## 4. GitHub 업로드 방법

```bash
cd HotdealAI
git status --short
git add .
git commit -m "Harden HotdealAI web service for Oracle Cloud deployment"
git remote add origin https://github.com/<USERNAME>/<REPO>.git
git push -u origin main
```

---

## 5. 오라클 서버 배포 방법 (`https://ssamgoo.p-e.kr/Hotdeal/`)

1. **코드 클론 및 가상환경 설치** (Ubuntu 서버):
   ```bash
   cd /home/ubuntu
   git clone https://github.com/<USERNAME>/<REPO>.git HotdealAI
   cd HotdealAI
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```
2. **서버용 `.env` 생성 및 파일 권한 제한 (`chmod 600`)**:
   ```bash
   cp .env.example .env
   nano .env
   chmod 600 /home/ubuntu/HotdealAI/.env
   ```
   - `GEMINI_API_KEY`, `FOOD_NUTRITION_API_KEY` 입력 (운영 배포 시 새 키 재발급 권장)
   - `APP_ENV=production`, `HOST=127.0.0.1`, `PORT=8000`, `ROOT_PATH=/Hotdeal`, `DAILY_AI_LIMIT=200`
   - `ALLOWED_ORIGINS=https://ssamgoo.p-e.kr`
3. **기존 로컬 `hotdeals.db` 초기 데이터 업로드 (`scp`)** (로컬 PC PowerShell에서 실행):
   ```powershell
   scp -i <SSH_KEY_PATH> "c:\Users\sjwnsf\Desktop\AI Project\Main_Archive\HotdealAI\hotdeals.db" ubuntu@<ORACLE_SERVER_IP>:/home/ubuntu/HotdealAI/hotdeals.db
   ```
   서버에서 권한 확인:
   ```bash
   chmod 600 /home/ubuntu/HotdealAI/hotdeals.db
   ```
4. **systemd 상시 실행 등록**:
   ```bash
   sudo cp deploy/hotdealai.service /etc/systemd/system/hotdealai.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now hotdealai
   sudo systemctl status hotdealai
   ```
5. **메인 포털 & HTTPS Nginx 연결**:
   - 메인 포털 페이지(`index.html`)는 별도 저장소(`https://github.com/Sjwnsf/Main_Archive.git`)에서 관리하며 `/var/www/ssamgoo-portal/index.html`로 배포합니다.
   ```bash
   sudo mkdir -p /var/www/ssamgoo-portal
   sudo cp deploy/nginx-ssamgoo.conf /etc/nginx/sites-available/ssamgoo.p-e.kr
   sudo ln -sf /etc/nginx/sites-available/ssamgoo.p-e.kr /etc/nginx/sites-enabled/ssamgoo.p-e.kr
   sudo nginx -t && sudo systemctl reload nginx
   ```
   *(오라클 클라우드 보안 목록 및 `ufw`에서는 `80`, `443`만 개방하고 `8000`, `3000` 포트는 외부 차단 상태를 유지하세요. 서버에서 DB 정리가 필요할 때는 SSH 접속 후 `curl -X DELETE http://127.0.0.1:8000/api/deals/ended`처럼 로컬에서 직접 호출할 수 있습니다.)*
