# 원격 개발과 독립 검수

기본값은 관제 전용이다. 개발을 허용할 프로젝트에만 아래 설정을 적용한다. [원격 워커](32-remote-worker.md)에서 서로 다른 기기와 계정으로 연결한 두 워커가 준비돼야 한다. 개발과 검수는 Codex 또는 AGY의 텍스트 응답을 사용한다.

## 운영자가 정하는 범위

등록 루트의 profiles.json 항목에 `development`를 추가한다. 값은 등록 루트 밖에 보관한 정책 JSON의 절대 경로다. 아래 예시에서 꺾쇠 부분은 운영자가 바꾼다. 저장소는 등록 루트와 같거나 그 아래에 있어야 한다.

```json
{
  "repository": "<Git 저장소 절대 경로>",
  "files": ["src/logic.rs", "tests/"],
  "peers": ["<개발 가능 기기의 32자리 연결 ID>", "<검수 가능 기기의 32자리 연결 ID>"],
  "workers": 2,
  "checks": [
    {"os": "windows", "command": ["cargo", "test", "--locked"], "timeout": 120},
    {"os": "macos", "host": "<SSH 설정 이름>", "command": ["cargo", "test", "--locked"], "timeout": 120}
  ]
}
```

- peers는 후보 목록이다. 순서로 역할을 고정하지 않는다. 계정 장부와 기기 상태를 기준으로 배정한다.
- files는 허용된 파일 또는 슬래시로 끝나는 디렉터리다. 업무마다 paths에 실제 파일을 지정한다. 모델은 지정한 커밋의 텍스트를 받아 수정본이나 신규 파일 내용을 반환한다. 삭제와 이름 변경은 지원하지 않는다. 기존 연결의 요청 8,192바이트와 응답 16,384바이트 제한에 맞춰 검수할 변경 전후 내용까지 작게 유지한다.
- checks는 운영자가 정한 필수 검사다. 현재 장비에서 실행할 검사는 host를 생략한다. 원격 검사는 SSH와 호환되는 crew-run 및 빌드 도구가 필요하다. 운영 대상에 맞게 os와 선택적인 arch를 지정한다. 원격 워커의 업무 수신 경로와 빌드 경로는 별개다.
- 빌드 장비는 전체 후보 소스를 받아 프로젝트 코드를 실행한다. Git 작업공간 격리는 OS 샌드박스를 제공하지 않는다. 신뢰할 수 있는 전용 빌드 환경을 쓰고 운영 키와 데이터에 대한 접근을 분리한다.

## 검수 전용 코드지도

정책에 `"review_sources": ["lib/", "src/core.rs"]`처럼 읽어도 되는 소스 파일 또는 디렉터리를 지정한다. 생략하면 기존처럼 변경 파일만 검토한다. 이 목록은 쓰기 권한인 files를 확장하지 않는다. 목록 안의 코드는 검수 모델로 전송될 수 있으므로 공개가 허용된 범위만 지정한다. 민감한 표현을 걸러내는 검사는 보조 수단이다.

매 검수마다 후보 Git 커밋에서 변경 파일의 정적 참조를 찾고, 허용된 정의를 경로·시작 줄·심볼과 함께 전달한다. 별도 서버나 수동 색인 갱신이 필요 없다. 개발 워커에게는 이 추가 자료가 전달되지 않는다. 모델이 저장소를 직접 탐색하거나 셸을 실행하지 않는다.

- Python의 단순 import, from … import 및 별칭과 Rust의 단순 use crate::… 경로를 지원한다. 같은 파일의 호출은 두 단계까지 추적한다. 동적 호출, 패키지 재노출, 여러 줄 import, 상수 값 등은 빠질 수 있다. 정적 발췌는 실행 증거를 대체하지 않는다.
- 최대 24개 경로, 원본 합계 160,000바이트, 최대 12개 정의와 발췌 예산 4,096바이트를 적용한다. 연결 메시지 여유가 작으면 직접 참조부터 우선한다. 중복 정의, 과대 정의, 민감 표현은 제외한다.
- task_get의 review_evidence에 Code map이 있으면 전달한 참조 위치를 확인할 수 있다. 검수 응답 형식 오류로 차단된 경우 리드는 task_decide의 retry_review로 동일 후보를 재검수할 수 있다. 기존 승인을 재사용하지 않는다. 반려, 원격 실행 결과 불명, 빌드 실패는 이 재검수 경로에서 제외한다.

## 시작과 인수

등록 루트에서 첫 명령을 한 번 실행한다. 나머지 두 서비스는 별도 프로세스로 실행한다. 이미 해당 루트에서 실행 중인 중계기는 중복 실행하지 않는다.

```text
crew-project <profiles.json 절대 경로> service develop-init
crew-project <profiles.json 절대 경로> service relay
crew-project <profiles.json 절대 경로> service develop
```

1. 초기화는 로컬 crew-integration이 없을 때만 HEAD에서 만든다. 이 브랜치는 서비스 전용으로 두고 체크아웃하지 않는다. 기존 작업 트리와 스테이징 내용은 업무 입력에 포함되지 않는다.
2. 새 리드 MCP 연결에서 status의 scoped_development와 worker_pool을 확인한다. develop에 epoch, title, scope, acceptance, paths를 전달한다. 재전송 시 같은 request_id를 사용한다. 명령과 대상 브랜치는 업무에서 지정할 수 없다.
3. 서비스는 crew-work/task-로 시작하는 브랜치와 전용 Git 인덱스를 사용한다. task_get으로 브랜치와 진행 상황을 확인한다. 검수자는 개발자와 다른 기기 및 계정에서 해당 후보를 검토한다.
4. 승인과 모든 지정 빌드가 같은 후보에서 성공하고 기준 커밋이 유지되면 로컬 crew-integration만 fast-forward한다. 기본 브랜치 반영과 원격 푸시, 배포는 별도 절차다. 작업 브랜치는 확인용으로 남는다.
5. 거절이나 검사 실패 시 결과를 확인하고 수정 업무를 등록한다. 기준이 바뀌면 최신 기준에서 재검증한다. 원격 실행 결과가 불확실하면 기존 실행부터 확인한다. 정책을 바꾼 경우 기존 업무의 정책과 달라질 수 있으므로 미결 업무를 먼저 확인한다.

상시 서비스 대신 develop-once로 한 단계씩 확인할 수 있다. 테스트는 임시 저장소와 시험용 CLI를 사용한다.

```text
py -3.13 -I -B tools/development_flow.py --bin target/release --continuous
py -3.13 -I -B tools/development_flow.py --bin target/release --scenario reject
py -3.13 -I -B tools/development_flow.py --bin target/release --scenario build-fails
py -3.13 -I -B tools/development_flow.py --bin target/release --scenario moved
```
