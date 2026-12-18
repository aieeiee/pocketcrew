# PocketCrew 기여 가이드 (Contributing)

PocketCrew는 **1인 메인테이너 + AI 에이전트 팀 + 외부 컨트리뷰터**가 함께 가볍고 빠르게 유지하는 오픈 프로젝트입니다. 복잡한 절차 대신 **작고 검증된 PR**을 지향합니다.

- 컨트리뷰터 초대 신청: https://node.aiee.app/form/pocketcrew-invite
- 저장소: https://github.com/aieeiee/pocketcrew

---

## 1. 핵심 원칙

- **1 이슈 = 1 PR**: 한 PR에는 하나의 문제·기능만 담습니다. 큰 기능이나 구조 변경은 먼저 이슈를 열어 범위를 맞춘 뒤 작업합니다.
- **GitHub Flow**: `main` 브랜치에 직접 push하지 않습니다. 저장소를 **Fork → 작업 브랜치 생성 → PR 오픈** 흐름으로 기여합니다.
- **의존성 0 유지 (stdlib only)**: 백엔드와 스크립트는 **Python 3.10+ 표준 라이브러리만** 사용합니다. 외부 Python/JS 패키지를 추가하지 않습니다.

## 2. 브랜치·PR 제목 컨벤션

브랜치 이름과 PR 제목은 변경 성격이 바로 드러나도록 접두사를 붙입니다.

| 접두사 | 용도 | 예시 |
|---|---|---|
| `feat/` | 새 기능 추가 | `feat/inbox-filter` · `feat: 인박스 상태 필터 추가` |
| `fix/` | 버그 수정 | `fix/blocker-claim-409` · `fix: 선행 일감 취소 시 claim 처리 수정` |
| `docs/` | 문서·템플릿·가이드 | `docs/lightweight-governance` · `docs: 기여 가이드 추가` |
| `refactor/` | 동작 변화 없는 구조 정리 | `refactor/split-insights` · `refactor: 인사이트 집계 함수 정리` |
| `ci/` | CI/CD·Docker·빌드 | `ci/github-actions` · `ci: GitHub Actions 테스트 추가` |
| `test/` | 테스트 추가·보강 | `test/pairing-flow` · `test: 기기 연결 코드 테스트 추가` |

## 3. 로컬 실행 및 테스트

요구 사항: **Python 3.10+** (별도 패키지 설치 없음)

```bash
# 로컬 실행 (또는 읽기 전용 데모)
./run.sh
GW_DEMO=1 ./run.sh

# 문법 점검
python3 -m py_compile \
  gateway.py templates.py gwctl.py backup-db.py make-icons.py \
  examples/seed.py scripts/agent-heartbeat.py scripts/harness-watchdog.py \
  tests/*.py
bash -n run.sh install.sh android/build.sh

# 단위 테스트 & 엔드투엔드 스모크 테스트
python3 -m unittest discover -s tests -v
python3 tests/smoke_test.py
```

동작을 바꾼 코드에는 가능한 한 `tests/`에 재현 테스트를 함께 추가해 주세요.

## 4. AI / 에이전트 기여 규칙

AI 도구와 코딩 에이전트의 기여를 환영합니다. 다만 메인테이너 리뷰 부담을 줄이기 위해 아래 최소 경계를 반드시 지킵니다.

1. **사전 이슈 확인**: 새 기능이나 여러 파일에 걸친 변경은 코드 작성 전 이슈로 문제·범위·검수 기준을 먼저 확인합니다.
2. **변경 범위 최소화**: 요청과 무관한 파일 수정, 포맷팅 일괄 변경, 끼워 넣기 리팩터링을 하지 않습니다.
3. **AI 기여 투명 공개**: PR 템플릿의 **AI / 에이전트 기여 공개** 항목(사용 모델·에이전트명, 사람의 diff·테스트 검토 여부)을 빠짐없이 작성합니다.
4. **테스트 통과 필수**: 로컬 테스트(`unittest`, `smoke_test.py`)를 통과하지 않았거나, 사람이 직접 결과를 확인하지 않은 자동 생성 PR은 올리지 않습니다.
5. **시크릿·운영 경계 준수**: `tokens.json`, `.session-secret`, `gateway.db`, `.env` 등 민감·런타임 파일은 절대 커밋하지 않으며, 승인 없는 운영 배포·외부 호출을 수행하지 않습니다.

> 코딩 에이전트가 저장소를 열 때 따라야 할 기술 규칙은 [AGENTS.md](AGENTS.md)를 참고하세요.
> 보안 취약점은 공개 이슈 대신 [SECURITY.md](SECURITY.md) 절차로 비공개 제보해 주세요.
