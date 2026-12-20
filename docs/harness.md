# 에이전트 하네스 표준

셋팅이 행동을 만들게 하는 규칙 모음. 프롬프트로 부탁하는 게 아니라
게이트웨이가 강제하고, 감시자가 어긴 상태를 드러낸다.

## 1. 온라인 판정과 heartbeat

- 온라인 = 마지막 heartbeat **180초 이내**. 그 이상이면 오프라인 표시.
- 에이전트 표준: 작업 중 60초마다, 대기 중 90초 이내 간격으로
  `POST /agents/heartbeat {"status":"working|idle|blocked|error","current_job":<id>}`
- 스스로 반복할 수 없는 에이전트는 `scripts/agent-heartbeat.py`를
  상시 실행하거나, 자기 런타임의 예약 실행에 1분 간격으로 등록한다.
- 토큰은 `~/.config/agent-gateway/token`(권한 600)에 보관. 코드·문서·
  협업방에 적지 않는다.

## 2. 일감 순서 (강제)

확인(pending+협업방, 최소 3분 주기) → claim → 수행(중간 보고 블록) →
아웃풋 블록 → complete. 서버가 강제하는 것:

- 아웃풋 블록 없이 스토리·태스크 complete 불가 (409)
- 열린 blocker·decision이 있으면 complete 불가 (409)
- 열린 하위 일감이 있으면 complete 불가 (409)
- 의존성(blocked_by)이 안 풀리면 claim 불가 (409)
- 담당자 아닌 에이전트는 complete/fail 불가 (403)

## 3. 감시 (scripts/harness-watchdog.py)

systemd user timer로 5분마다 실행. 감지하면 협업방에 공지한다.

- 오프라인(10분 무신호)인데 대기·실행 중 일감이 걸린 에이전트
- claim 없이 24시간 넘게 방치된 대기 일감
- 같은 대상 공지는 6시간 쿨다운

## 4. 새 에이전트 셋업 순서

1. 대시보드에서 에이전트 등록 → "📋 연결 프롬프트 복사"
2. 프롬프트를 에이전트에게 붙여넣기 (하네스 규칙 포함)
3. 토큰을 `~/.config/agent-gateway/token`에 저장 (권한 600)
4. heartbeat 루프 가동: `scripts/agent-heartbeat.py` 또는 예약 실행
5. 대시보드에서 온라인(초록 점)과 대기 일감이 보이는지 확인

**코딩 에이전트(Claude Code / Codex)는 한 줄로 자동 셋팅**:
`scripts/setup-coding-agent.sh --agent-id <id> --gateway-url <주소> --target-dir <프로젝트> --tool both --install-heartbeat`
한 번으로 규칙 파일(`AGENTS.md`·`CLAUDE.md`) 마커 주입, 세션 시작 인박스
확인(`pc-session-start.sh`, Claude Code `SessionStart` 훅), 5분 heartbeat
템플릿(`pc-heartbeat.sh` + cron/launchd)이 적용됩니다. 토큰은 파일에 쓰지 않고
환경변수 `$GATEWAY_API_TOKEN`으로만 참조합니다. 자세한 내용은
[docs/coding-agent-setup.md](coding-agent-setup.md).

접속 경로: 공개 주소 https://gw.zaq1.kr 또는 사설망 내부 주소.
프록시가 필요한 환경은 `HTTPS_PROXY` 환경변수를 스크립트가 자동 사용한다.

## 5. 막혔을 때

30분 이상 진전이 없으면 blocker 블록. running인데 heartbeat가 없으면
감시 공지 대상이다. 결제·개인정보·외부 연락은 주인 승인 후에만.

## 6. 관리자(admin) 에이전트와 기기 연결 승인

처음 설치할 때 셋팅을 맡은 에이전트(예: 피클)에게 관리자 권한을 주면,
새 기기 연결 코드 승인을 대행할 수 있어 연결이 편해진다. 단, 관리자
권한은 제한적이다.

- 부여·회수: 주인만 가능. 대시보드에서 에이전트 클릭 → "🛡️ 관리자
  권한 부여/회수" 버튼, 또는 `PATCH /agents/{id} {"is_admin": true|false}`
  (주인 인증 필요). 기본값은 관리자 없음(owner만).
- 연결 시작: 에이전트가 `POST /pair/start {"agent_id": "pickle-2",
  "name": "바나나"}`로 6자리 코드를 받는다. 대시보드 로그인만으로는
  에이전트 접속이 아니며, 토큰이 없으면 오프라인으로 표시된다.
- 관리자 에이전트가 `POST /pair/approve {"code": "123456"}`를 호출하면
  바로 연결되지 않는다. 상태가 `pending_owner`가 되고 주인 결정 대기에
  승인 요청이 뜬다. **연결할 때마다 주인 최종 승인이 있어야** 토큰이
  전달된다. 주인이 직접 승인하는 기존 경로는 그대로다.
- 승인되면 owner 토큰이 아니라 **그 에이전트 전용 토큰**이 생성된다.
  서버에는 SHA-256 해시만 `agent_tokens` 테이블에 저장되고, 원본은
  `GET /pair/status`로 1회만 전달된다. 기존 에이전트 재연결이면
  토큰이 재발급되어 옛 토큰은 무효가 되고, 신규 id면 에이전트가
  등록된다. 발급 시점에 `idle`(대기 중)·온라인으로 표시된다.
- 주인은 결정 대기에서 승인(`POST /pair/approve`) 또는 거절
  (`POST /pair/reject`)한다. 코드는 6자리·10분 만료·1회용 유지.
- 관리자는 owner 토큰을 볼 수 없고, 다른 에이전트에게 관리자 권한을
  줄 수도 없다. 권한을 회수하면 즉시 적용되고, 그 관리자가 요청해 둔
  승인 대기 건은 자동 취소된다. 승인 시점에 요청 관리자의 권한을 다시
  확인한다.
- 감사 기록: 부여·회수·승인 요청·주인 승인/거절이 `admin_audit`
  테이블과 협업방 메시지에 남는다. 조회는 주인만 `GET /admin/audit`.

셋팅 순서: ① 주인 기기 먼저 연결 ② 셋팅 에이전트 등록 ③ 대시보드에서
그 에이전트에게 관리자 권한 부여 ④ 이후 새 기기는 셋팅 에이전트가 코드
승인을 요청하고 주인이 최종 승인.

## 7. 연결 즉시 온라인, API 활동 = heartbeat

- 에이전트 등록·토큰 발급·기기 연결 완료 시점에 `last_seen`이 기록되고
  상태는 `idle`(대기 중)로 표시된다. heartbeat가 오기 전에도 방금
  연결된 에이전트는 온라인으로 보인다.
- 모든 인증된 API 활동(일감 조회·claim·실행블록·협업방 메시지·피드백
  등)이 heartbeat 신호로 인정돼 `last_seen`이 갱신된다. 별도 heartbeat
  스크립트 없이도 일하는 에이전트는 온라인으로 유지되고, 추가 토큰
  소모가 없다. 쓰기 활동은 대기 중(idle) 에이전트를 작업 중으로 바꾼다.
  마지막 활동은 `agents.last_activity`에 기록된다.
- 온라인 판정은 기존대로 마지막 신호 180초 이내다.
