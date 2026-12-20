# AGENTS.md — PocketCrew 코딩 에이전트 정본 규칙

> **한 줄 정체성:** PocketCrew(에이전트 그룹웨어)는 **Python 3.10+ 표준 라이브러리 전용(의존성 0)** + **SQLite** 기반의 단일 자가호스팅 에이전트 그룹웨어입니다.
> 셋팅·사용 안내 문맥은 [llms.txt](llms.txt), 기여 절차는 [CONTRIBUTING.md](CONTRIBUTING.md)를 함께 참고하세요.

---

## 1. 핵심 파일 맵

| 경로 | 역할 |
|---|---|
| `gateway.py` | HTTP 게이트웨이 본체 (SQLite 스키마, REST API, 인증·세션·기기 연결 코드, 하네스, 내보내기) |
| `dashboard.html` | 단일 파일 웹 대시보드(HTML/CSS/JS, PWA, 인박스·목표·그래프 뷰) |
| `templates.py` | 팀·목표 시드 템플릿 정의 |
| `gwctl.py` | 게이트웨이 제어용 CLI (`python3 gwctl.py --help`) |
| `make-icons.py` | PWA 아이콘(`icon-192.png`, `icon-512.png`) 생성 스크립트 |
| `Dockerfile` / `docker-compose.yml` | 컨테이너 이미지 빌드 및 실행 설정 |
| `run.sh` / `install.sh` / `backup-db.py` | 로컬 실행, systemd 서비스 등록, SQLite 백업 스크립트 |
| `android/` | Android WebView 래퍼 앱 소스 및 `android/build.sh` |
| `tests/` | `test_*.py`(unittest 회귀 테스트), `smoke_test.py`(임시 포트·DB 엔드투엔드 스모크) |
| `docs/` | `API.md`, `PLANNING.md`, `SETUP.md`, `harness.md`, `REPO_GOVERNANCE.md` 등 |

---

## 2. 필수 검증 명령

코드나 스크립트를 수정했다면 커밋·PR 전에 아래 명령을 실제로 실행해 통과를 확인합니다.

```bash
# 1) Python / Shell 문법 점검
python3 -m py_compile \
  gateway.py templates.py gwctl.py backup-db.py make-icons.py \
  examples/seed.py scripts/agent-heartbeat.py scripts/harness-watchdog.py \
  tests/*.py
bash -n run.sh install.sh android/build.sh \
  scripts/setup-coding-agent.sh scripts/pc-session-start.sh scripts/pc-heartbeat.sh

# 2) 단위 테스트
python3 -m unittest discover -s tests -v

# 3) 게이트웨이 스모크 테스트 (임시 포트 18787 / 임시 DB 사용)
python3 tests/smoke_test.py
```

- 문서·YAML만 수정한 경우에도 `.github/ISSUE_TEMPLATE/*.yml`은 YAML 파싱 검증을 수행하고 `git diff`로 불필요한 변경이 없는지 확인합니다.

---

## 3. 절대 금지 사항

1. **외부 패키지 의존성 추가 금지**: `pip`, `npm`, 서드파티 Python/JS 라이브러리를 도입하지 않습니다. Python 3.10+ 표준 라이브러리와 바닐라 HTML/CSS/JS 원칙을 유지합니다.
2. **시크릿·런타임 파일 커밋 금지**: `tokens.json`, `.session-secret`, `gateway.db`, `gateway.db-*`, `.env`, `files/`, `backups/`, `android/keystore.*`를 절대 Git에 추가하거나 로그·PR에 평문으로 노출하지 않습니다.
3. **범위 밖 대규모 수정 금지**: 이슈와 무관한 파일 편집, 전체 포맷팅, 끼워 넣기 리팩터링을 금지합니다.
4. **무단 운영 배포·파괴적 변경 금지**: 사용자·메인테이너 명시 승인 없이 운영 서버 배포, `main` 직접 push, 강제 푸시(`--force`), 데이터 삭제·덮어쓰기를 실행하지 않습니다.
5. **보안 경계 임의 완화 금지**: 인증·토큰 검증·`GW_OWNER_CIDRS`·완료 게이트 같은 안전장치를 테스트 통과나 편의를 위해 약화·우회하지 않습니다.

---

## 4. PR · 이슈 규격

- **1 이슈 = 1 PR**: 작업 전 관련 이슈를 확인(또는 생성)하고, PR 본문에 `Closes #<번호>`를 연결합니다.
- **템플릿 준수**: 이슈는 `.github/ISSUE_TEMPLATE/` 양식을, PR은 `.github/PULL_REQUEST_TEMPLATE.md` 양식을 그대로 사용합니다.
- **AI 기여 명시 필수**: PR 본문의 **AI / 에이전트 기여 공개** 체크박스와 사용 모델·에이전트명을 반드시 기입하고, 실행한 검증 결과를 남깁니다.
