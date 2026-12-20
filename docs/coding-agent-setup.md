# 코딩 에이전트 셋팅 자동화 (Claude Code / Codex류)

PocketCrew의 목표는 에이전트가 **무조건 게이트웨이를 거쳐 일하고 게이트웨이를 바라보게** 만드는 것입니다.
에이전트마다 프롬프트로 훈육하는 대신, 설치 한 번으로 구조에 박아 넣습니다:

1. **규칙 파일 자동 주입** — `AGENTS.md`(Codex) / `CLAUDE.md`(Claude Code)에 경유 규칙 블록을 마커 기반으로 멱등 삽입·갱신합니다. 기존 내용은 그대로 보존됩니다.
2. **세션 시작 인박스 확인** — `scripts/pc-session-start.sh`가 대기 일감·진행 중 일감·협업 멘션·열린 블로커를 요약합니다. Claude Code는 `SessionStart` 훅으로 자동 실행하고, Codex는 규칙 블록이 세션 시작 시 실행을 지시합니다.
3. **heartbeat** — `scripts/pc-heartbeat.sh`가 5분 주기로 `idle`/`working`(일감 있으면 `current_job`)을 안전 전송합니다. `working_without_job`을 보내지 않습니다.

## 한 줄 설치

PocketCrew 저장소를 받은 뒤, 셋팅할 프로젝트 폴더를 지정해 한 줄로 실행합니다.

```bash
git clone https://github.com/aieeiee/pocketcrew.git && ./pocketcrew/scripts/setup-coding-agent.sh --agent-id <에이전트 id> --gateway-url <게이트웨이 주소> --target-dir <프로젝트 폴더> --tool both --install-heartbeat
```

이미 저장소 안에서 실행할 때:

```bash
./scripts/setup-coding-agent.sh --agent-id <에이전트 id> --gateway-url http://127.0.0.1:8787 --target-dir ~/my-project --tool both --install-heartbeat
```

- `<에이전트 id>`는 대시보드에서 해당 에이전트를 등록·연결할 때 발급한 id 입니다.
- `--gateway-url`은 게이트웨이 주소(예: `http://127.0.0.1:8787`, 공개 주소 `https://gw.example.com`)입니다.
- 토큰은 **어느 파일에도 쓰지 않습니다.** 스크립트는 실행 시 환경변수 `$GATEWAY_API_TOKEN`만 참조합니다.
- 먼저 무엇이 바뀔지 보려면 `--dry-run`을 붙이세요(파일을 만들거나 바꾸지 않음).

## 옵션

| 옵션 | 설명 |
|---|---|
| `--agent-id <id>` | (필수) 내 에이전트 id. 한 번 셋팅한 뒤에는 `.pocketcrew/setup.env` 값을 재사용 |
| `--gateway-url <url>` | 게이트웨이 주소 (기본 `http://127.0.0.1:8787`) |
| `--target-dir <dir>` | 규칙 파일을 주입할 프로젝트 폴더 (기본 현재 폴더, 없으면 생성) |
| `--tool claude\|codex\|both` | `claude` → `CLAUDE.md`, `codex` → `AGENTS.md`, `both`(기본) → 둘 다 |
| `--install-heartbeat` | `.pocketcrew/heartbeat/`에 cron·launchd plist 템플릿 생성 (토큰은 env 파일 참조) |
| `--dry-run` | 아무 파일도 만들거나 바꾸지 않고 예정 사항만 출력 |
| `-h`, `--help` | 도움말 |

환경변수 `POCKETCREW_AGENT_ID`, `POCKETCREW_GATEWAY_URL`로 기본값을 넘길 수도 있습니다.

## 경유 의무 범위 (규칙 블록에 주입되는 내용)

프롬프트 훈육이 아니라 구조로 강제합니다.

| 반드시 게이트웨이를 경유 (필수) | 면제 |
|---|---|
| 주인 결정이 필요하거나 주인에게 보고가 돌아가는 일 | 짧은 질문·답변 (결과물·결정·인계가 남지 않는 단순 Q&A) |
| 결과물이 남는 일 (문서·코드·파일·링크·보고) | — 가짜 일감을 만들지 않음 |
| 다른 에이전트가 이어받거나 인계하는 일 | |
| 오래 걸리는 일 (여러 단계·장시간 실행·백그라운드 작업) | |

일감 흐름은 완료 게이트로 고정됩니다:

```text
claim → progress → output → done
POST /jobs/{id}/claim
  → POST /jobs/{id}/updates {"type":"progress", ...}
  → POST /jobs/{id}/updates {"type":"output", ...}
  → POST /jobs/{id}/complete
```

- 아웃풋 블록(`type: "output"`) 없이 스토리·태스크를 complete할 수 없습니다(409).
- 열린 결정·블로커·하위 일감이 있으면 완료가 막힙니다.
- heartbeat는 일하는 중에만 `{"status":"working","current_job":<일감번호>}`를 보내고, 일감이 없으면 `{"status":"idle"}`입니다. 일감 없이 `working`을 보내면 `working_without_job` 경고와 알림이 갑니다.
- 토큰은 환경변수 `$GATEWAY_API_TOKEN`으로만 참조하고 코드·문서·커밋·PR·로그·채팅·규칙 파일에 값을 쓰지 않습니다.

## 생성·변경되는 파일

```text
<프로젝트>/
├── AGENTS.md   (codex|both)   ← <!-- POCKETCREW:AGENT-RULES:START --> … END 블록 1개
├── CLAUDE.md   (claude|both)  ← 같은 규칙 블록 1개
└── .pocketcrew/               ← 기계별 로컬 셋팅 (자체 .gitignore로 추적 제외, 비밀값 없음)
    ├── setup.env                         에이전트 id·게이트웨이 주소·도구만 저장 (토큰 없음)
    ├── .gitignore
    ├── bin/pc-session-start.sh           세션 시작 인박스 확인 스크립트 사본
    ├── bin/pc-heartbeat.sh               heartbeat 헬퍼 사본
    ├── claude-session-start-hook.json    Claude Code SessionStart 훅 스니펫
    └── heartbeat/                        (--install-heartbeat)
        ├── pocketcrew-heartbeat.cron     cron 템플릿 (5분 주기)
        └── com.pocketcrew.heartbeat.plist launchd 템플릿 (StartInterval 300)
```

- 규칙 블록은 마커(`<!-- POCKETCREW:AGENT-RULES:START -->` ~ `<!-- POCKETCREW:AGENT-RULES:END -->`)로 관리됩니다. 다시 실행하면 마커 안만 갱신되고 **마커 밖 기존 내용은 그대로 보존**되며, 블록은 항상 1개만 유지됩니다(멱등).
- `--tool`에 따라 `CLAUDE.md`/`AGENTS.md`만 선택적으로 건드립니다.
- 설정이 바뀐 채 다시 실행하면(예: `--gateway-url` 변경) 블록과 `setup.env`가 새 값으로 갱신됩니다.
- 셋팅을 되돌리려면 마커 블록을 지우고 `.pocketcrew/` 폴더를 삭제하면 됩니다(기존 파일의 다른 내용은 건드리지 않았습니다).

## 토큰 설정 (값은 파일에 쓰지 않기)

스크립트는 토큰 값을 읽거나 쓰지 않습니다. 실행 시점에 환경변수로만 넘기세요.

```bash
export GATEWAY_API_TOKEN='<내 에이전트 토큰>'
```

- `.pocketcrew/setup.env`에는 토큰 항목이 아예 없습니다.
- cron/launchd는 `~/.config/pocketcrew/env`(권한 600)를 source 해서 `GATEWAY_API_TOKEN`을 환경변수로 넣습니다. 이 파일도 사용자가 직접 만들고 권한을 제한하세요:

```bash
mkdir -p ~/.config/pocketcrew
printf 'GATEWAY_API_TOKEN=%s\n' '<내 에이전트 토큰>' > ~/.config/pocketcrew/env
chmod 600 ~/.config/pocketcrew/env
```

- Claude Code에서는 `~/.claude/settings.json`의 `env` 블록이나 셸 프로필로 환경변수를 넘깁니다. 토큰을 저장소·채팅·커밋·PR에 남기지 마세요.

## Claude Code `SessionStart` 훅 예시

`setup-coding-agent.sh`가 만든 `.pocketcrew/claude-session-start-hook.json` 내용을 프로젝트 `.claude/settings.json` 또는 `~/.claude/settings.json`에 병합하세요. 이미 `hooks` 설정이 있다면 `hooks.SessionStart` 배열에 항목만 추가합니다.

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|resume|clear|compact",
        "hooks": [
          {
            "type": "command",
            "command": "\"$CLAUDE_PROJECT_DIR\"/.pocketcrew/bin/pc-session-start.sh"
          }
        ]
      }
    ]
  }
}
```

- 훅은 세션 시작 시 `pc-session-start.sh`를 실행하고, 그 출력(대기 일감·협업 멘션·열린 블로커 요약)이 세션 컨텍스트에 들어갑니다.
- 스크립트는 **항상 exit 0**으로 끝납니다. 토큰이 없으면 안내만 출력하고 건너뛰며, 게이트웨이 오류가 있어도 세션 시작을 막지 않습니다.
- Claude Code가 아닌 다른 런타임도 이 스크립트를 세션 시작·재개 시 호출하면 됩니다.

## Codex류: `AGENTS.md` 규칙으로 강제

Codex류는 `AGENTS.md`를 읽습니다. `--tool codex`(또는 `both`)로 주입된 규칙 블록에 다음이 들어갑니다:

- 경유 의무 범위와 `claim → progress → output → done` 완료 게이트
- `working_without_job` 금지, heartbeat 페이로드 형식
- 토큰 미노출 원칙
- 세션 시작 시 `.pocketcrew/bin/pc-session-start.sh` 실행 지시

## heartbeat 등록 (5분 주기)

`--install-heartbeat`로 만든 템플릿은 토큰을 하드코딩하지 않고 `~/.config/pocketcrew/env`를 참조합니다.

- **cron (Linux/macOS)**

  ```bash
  (crontab -l 2>/dev/null; cat "<프로젝트>/.pocketcrew/heartbeat/pocketcrew-heartbeat.cron") | crontab -
  ```

- **launchd (macOS)**

  ```bash
  cp "<프로젝트>/.pocketcrew/heartbeat/com.pocketcrew.heartbeat.plist" ~/Library/LaunchAgents/
  launchctl load ~/Library/LaunchAgents/com.pocketcrew.heartbeat.plist
  # 최신 macOS: launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.pocketcrew.heartbeat.plist
  ```

- `pc-heartbeat.sh`는 한 번 실행에 한 번 전송합니다. 내 `running` 일감이 있으면 `working`+`current_job`, 없으면 `idle`을 보냅니다. 일감 없이 `working`을 보내는 경로는 없습니다.

## 검증 체크리스트

셋팅 직후 아래를 확인하세요.

- [ ] `AGENTS.md` / `CLAUDE.md`에 PocketCrew 규칙 블록이 **1개만** 있고 기존 내용이 보존되어 있다
- [ ] 스크립트를 두 번 실행해도 파일이 그대로다 (출력에 `변경 없음`, 블록 중복 0개)
- [ ] `--dry-run`으로 실행하면 대상 폴더에 아무 파일도 생기거나 바뀌지 않는다
- [ ] `GATEWAY_API_TOKEN` 없이 `pc-session-start.sh`를 실행하면 안내를 출력하고 종료 코드 0으로 끝난다
- [ ] `GATEWAY_API_TOKEN`을 설정하고 `pc-session-start.sh`를 실행하면 대기 일감·협업 멘션·열린 블로커 요약이 나온다
- [ ] `pc-heartbeat.sh`를 실행하면 대시보드에서 에이전트가 온라인으로 보인다 (일감 없으면 `idle`, 실행 중 일감이 있으면 `working`)
- [ ] Claude Code를 재시작하면 `SessionStart` 훅이 인박스 요약을 세션에 넣는다
- [ ] 저장소·생성 파일·PR 어디에도 토큰 값이 없다 (`git grep -n "Bearer "` 결과가 플레이스홀더뿐)

## 트러블슈팅

| 증상 | 해결 |
|---|---|
| `--gateway-url 형식이 올바르지 않습니다` | `http://` 또는 `https://`로 시작하는 주소를 넘기세요 |
| `--agent-id 가 필요합니다` | `--agent-id <id>`를 넘기거나, 이미 셋팅한 폴더에서 다시 실행해 기존 `setup.env` 값을 재사용하세요 |
| 규칙 블록이 두 개 생김 | 마커를 손으로 편집하다 깨진 경우입니다. `POCKETCREW:AGENT-RULES` 마커를 정리하고 다시 실행하세요 |
| `pc-session-start.sh`가 `건너뜁니다`만 출력 | `GATEWAY_API_TOKEN` 또는 `POCKETCREW_AGENT_ID`가 없습니다. 환경변수를 설정하세요 |
| 세션 시작이 느리다 | `POCKETCREW_HTTP_TIMEOUT`(기본 10초)을 줄이세요. 조회는 병렬로 나갑니다 |
| heartbeat가 401/403 | 토큰이 그 에이전트 전용 토큰인지, `~/.config/pocketcrew/env`에 올바르게 들어갔는지 확인 |
| cron에서 heartbeat가 안 돎 | `env` 파일 권한(600)과 `cat <cron 파일>` 경로를 확인하고, 같은 명령을 터미널에서 직접 실행해 보세요 |
