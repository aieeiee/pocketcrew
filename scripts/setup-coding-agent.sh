#!/usr/bin/env bash
# PocketCrew 코딩 에이전트 셋팅 자동화 (Claude Code / Codex류)
#
# 프롬프트로 부탁하는 대신 구조로 강제한다:
#   1) AGENTS.md / CLAUDE.md 규칙 블록 주입 (마커 기반 멱등 갱신, 기존 내용 보존)
#   2) 세션 시작 인박스 확인 스크립트(pc-session-start.sh) + Claude Code SessionStart 훅 스니펫
#   3) heartbeat 헬퍼(pc-heartbeat.sh) + cron / launchd plist 템플릿 생성(선택 --install-heartbeat)
#
# 토큰은 어느 파일에도 저장하지 않는다. 스크립트는 항상 환경변수 $GATEWAY_API_TOKEN만 참조한다.
#
# 사용법:
#   ./scripts/setup-coding-agent.sh \
#     --agent-id <에이전트 id> --gateway-url <게이트웨이 주소> \
#     --target-dir <프로젝트 폴더> --tool both [--install-heartbeat] [--dry-run]
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

BLOCK_START='<!-- POCKETCREW:AGENT-RULES:START -->'
BLOCK_END='<!-- POCKETCREW:AGENT-RULES:END -->'
DEFAULT_GATEWAY_URL='http://127.0.0.1:8787'

usage() {
  cat <<'EOF'
PocketCrew 코딩 에이전트 셋팅 자동화

사용법:
  scripts/setup-coding-agent.sh --agent-id <id> [옵션]

필수:
  --agent-id <id>         게이트웨이에 등록된 내 에이전트 id (예: my-agent)
                          한 번 셋팅한 뒤에는 .pocketcrew/setup.env 값을 재사용할 수 있음

옵션:
  --gateway-url <url>     게이트웨이 주소 (기본: http://127.0.0.1:8787)
  --target-dir <dir>      규칙 파일을 주입할 프로젝트 폴더 (기본: 현재 폴더, 없으면 생성)
  --tool <name>           claude | codex | both (기본: both)
                            claude → CLAUDE.md, codex → AGENTS.md, both → 둘 다
  --install-heartbeat     .pocketcrew/heartbeat/ 에 cron·launchd plist 템플릿 생성
                          (토큰은 env 파일 참조 — 하드코딩하지 않음)
  --dry-run               아무 파일도 만들거나 바꾸지 않고 예정 사항만 출력
  -h, --help              이 도움말

환경변수:
  GATEWAY_API_TOKEN       에이전트 토큰. 이 스크립트는 값을 읽거나 쓰지 않으며,
                          pc-session-start.sh / pc-heartbeat.sh 가 실행 시점에 참조한다.
  POCKETCREW_AGENT_ID, POCKETCREW_GATEWAY_URL 로도 기본값을 넘길 수 있음.

예시 (한 줄):
  ./scripts/setup-coding-agent.sh --agent-id my-agent --gateway-url http://127.0.0.1:8787 --target-dir ~/my-project --tool both --install-heartbeat
EOF
}

die() { echo "오류: $*" >&2; exit 1; }
die_usage() { echo "오류: $*" >&2; echo "도움말: $0 --help" >&2; exit 2; }

# ---- 인자 파싱 ------------------------------------------------------------
DRY_RUN=0
INSTALL_HEARTBEAT=0
AGENT_ID="${POCKETCREW_AGENT_ID:-${AGENT_ID:-}}"
GATEWAY_URL="${POCKETCREW_GATEWAY_URL:-${GATEWAY_URL:-}}"
TARGET_DIR="${POCKETCREW_TARGET_DIR:-.}"
TOOL="${POCKETCREW_TOOL:-}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --install-heartbeat) INSTALL_HEARTBEAT=1; shift ;;
    --agent-id)
      [ "$#" -ge 2 ] || die_usage "--agent-id 뒤에 값이 필요합니다"
      AGENT_ID="$2"; shift 2 ;;
    --agent-id=*) AGENT_ID="${1#*=}"; shift ;;
    --gateway-url)
      [ "$#" -ge 2 ] || die_usage "--gateway-url 뒤에 값이 필요합니다"
      GATEWAY_URL="$2"; shift 2 ;;
    --gateway-url=*) GATEWAY_URL="${1#*=}"; shift ;;
    --target-dir)
      [ "$#" -ge 2 ] || die_usage "--target-dir 뒤에 값이 필요합니다"
      TARGET_DIR="$2"; shift 2 ;;
    --target-dir=*) TARGET_DIR="${1#*=}"; shift ;;
    --tool)
      [ "$#" -ge 2 ] || die_usage "--tool 뒤에 값이 필요합니다"
      TOOL="$2"; shift 2 ;;
    --tool=*) TOOL="${1#*=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die_usage "알 수 없는 옵션: $1" ;;
  esac
done

# ---- 대상 폴더 확인 ------------------------------------------------------
if [ -e "$TARGET_DIR" ] && [ ! -d "$TARGET_DIR" ]; then
  die "--target-dir 가 폴더가 아닙니다: $TARGET_DIR"
fi

resolve_target() {
  if [ -d "$TARGET_DIR" ]; then
    (cd "$TARGET_DIR" && pwd -P)
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$TARGET_DIR"
    return 0
  fi
  case "$TARGET_DIR" in
    /*) printf '%s\n' "$TARGET_DIR" ;;
    *) printf '%s/%s\n' "$(pwd)" "$TARGET_DIR" ;;
  esac
}
TARGET_DIR="$(resolve_target)"

# 기존 셋팅값 재사용 (명령줄·환경변수 값이 항상 우선)
_ARG_AGENT_ID="$AGENT_ID"
_ARG_GATEWAY_URL="$GATEWAY_URL"
_ARG_TOOL="$TOOL"
if [ -f "$TARGET_DIR/.pocketcrew/setup.env" ]; then
  # shellcheck disable=SC1090,SC1091
  . "$TARGET_DIR/.pocketcrew/setup.env"
fi
[ -n "$_ARG_AGENT_ID" ] || _ARG_AGENT_ID="${POCKETCREW_AGENT_ID:-}"
[ -n "$_ARG_GATEWAY_URL" ] || _ARG_GATEWAY_URL="${POCKETCREW_GATEWAY_URL:-}"
[ -n "$_ARG_TOOL" ] || _ARG_TOOL="${POCKETCREW_TOOL:-}"
AGENT_ID="$_ARG_AGENT_ID"
GATEWAY_URL="$_ARG_GATEWAY_URL"
TOOL="$_ARG_TOOL"
[ -n "$GATEWAY_URL" ] || GATEWAY_URL="$DEFAULT_GATEWAY_URL"
[ -n "$TOOL" ] || TOOL="both"

# ---- 값 검증 --------------------------------------------------------------
[ -n "$AGENT_ID" ] || die_usage "--agent-id 가 필요합니다 (예: --agent-id my-agent)"
case "$AGENT_ID" in
  *[!A-Za-z0-9._:@-]*) die_usage "에이전트 id에 쓸 수 없는 문자가 있습니다: $AGENT_ID" ;;
esac
case "$TOOL" in
  claude|codex|both) ;;
  *) die_usage "--tool 은 claude, codex, both 중 하나여야 합니다: $TOOL" ;;
esac
GATEWAY_URL="${GATEWAY_URL%/}"
if ! printf '%s' "$GATEWAY_URL" | grep -Eq '^https?://[][A-Za-z0-9._~:/?#@!&()*+,;=%-]+$'; then
  die_usage "--gateway-url 형식이 올바르지 않습니다: $GATEWAY_URL"
fi

for helper in pc-session-start.sh pc-heartbeat.sh; do
  [ -f "$SCRIPT_DIR/$helper" ] || die "필수 스크립트가 없습니다: $SCRIPT_DIR/$helper"
done

if [ ! -d "$TARGET_DIR" ] && [ "$DRY_RUN" -eq 0 ]; then
  mkdir -p "$TARGET_DIR" || die "대상 폴더를 만들지 못했습니다: $TARGET_DIR"
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/pocketcrew-setup.XXXXXX")" || die "임시 폴더를 만들지 못했습니다"
trap 'rm -rf "$TMP_DIR"' EXIT

POCKETCREW_DIR="$TARGET_DIR/.pocketcrew"
BIN_DIR="$POCKETCREW_DIR/bin"
HOOK_FILE="$POCKETCREW_DIR/claude-session-start-hook.json"
CONFIG_FILE="$POCKETCREW_DIR/setup.env"
GITIGNORE_FILE="$POCKETCREW_DIR/.gitignore"
HB_DIR="$POCKETCREW_DIR/heartbeat"
CRON_FILE="$HB_DIR/pocketcrew-heartbeat.cron"
PLIST_FILE="$HB_DIR/com.pocketcrew.heartbeat.plist"

sed_escape() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/&/\\&/g' -e 's/|/\\|/g'
}
xml_escape() {
  printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g' -e 's/"/\&quot;/g'
}
json_escape() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

apply_file() {
  # apply_file <dest> <src> <mode>
  local dest="$1" src="$2" mode="$3"
  local rel="${dest#$TARGET_DIR/}"
  local existed=0
  [ -f "$dest" ] && existed=1
  if [ "$existed" -eq 1 ] && cmp -s "$dest" "$src"; then
    if [ "$DRY_RUN" -eq 0 ]; then chmod "$mode" "$dest" 2>/dev/null || true; fi
    echo "  = 변경 없음: $rel"
    return 0
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    if [ "$existed" -eq 1 ]; then
      echo "  [dry-run] 갱신 예정: $rel"
    else
      echo "  [dry-run] 생성 예정: $rel"
    fi
    return 0
  fi
  mkdir -p "$(dirname "$dest")" || die "폴더를 만들지 못했습니다: $(dirname "$dest")"
  cp "$src" "$dest" || die "파일을 쓰지 못했습니다: $dest"
  chmod "$mode" "$dest" 2>/dev/null || true
  if [ "$existed" -eq 1 ]; then
    echo "  ~ 갱신: $rel"
  else
    echo "  + 생성: $rel"
  fi
}

echo "PocketCrew 코딩 에이전트 셋팅"
if [ "$DRY_RUN" -eq 1 ]; then
  echo "  모드: --dry-run (파일을 만들거나 바꾸지 않습니다)"
fi
echo "  에이전트: $AGENT_ID"
echo "  게이트웨이: $GATEWAY_URL"
echo "  도구: $TOOL"
echo "  대상 폴더: $TARGET_DIR"
echo ""

# ---- 1. .pocketcrew/setup.env (비밀값 없음) ------------------------------
cat > "$TMP_DIR/setup.env" <<EOF
# PocketCrew coding-agent setup (auto-generated by scripts/setup-coding-agent.sh)
# 비밀값은 저장하지 않는다. 토큰은 실행 시 환경변수 \$GATEWAY_API_TOKEN으로만 참조한다.
POCKETCREW_AGENT_ID='$AGENT_ID'
POCKETCREW_GATEWAY_URL='$GATEWAY_URL'
POCKETCREW_TOOL='$TOOL'
EOF

# ---- 2. 헬퍼 스크립트 복사 ------------------------------------------------
cp "$SCRIPT_DIR/pc-session-start.sh" "$TMP_DIR/pc-session-start.sh"
cp "$SCRIPT_DIR/pc-heartbeat.sh" "$TMP_DIR/pc-heartbeat.sh"

# ---- 3. 규칙 블록 (AGENTS.md / CLAUDE.md 공통) ---------------------------
cat > "$TMP_DIR/rules_block.md" <<'RULES_EOF'
<!-- POCKETCREW:AGENT-RULES:START -->
## PocketCrew 게이트웨이 경유 규칙 (자동 주입 · 강제)

> `scripts/setup-coding-agent.sh`가 관리하는 블록입니다. 마커 안의 내용만 자동 갱신되며 마커 밖 내용은 그대로 보존됩니다.
> 게이트웨이: `__GATEWAY_URL__` · 내 에이전트 id: `__AGENT_ID__` · 토큰: 환경변수 `$GATEWAY_API_TOKEN` 참조 (값 하드코딩 금지)

### 1. 경유 의무 범위 (프롬프트 훈육이 아니라 구조로 강제)
- 다음 중 하나라도 해당하면 반드시 게이트웨이 일감을 경유한다.
  - 주인 결정이 필요하거나 주인에게 보고가 돌아가는 일
  - 결과물이 남는 일 (문서·코드·파일·링크·보고)
  - 다른 에이전트가 이어받거나 인계하는 일
  - 오래 걸리는 일 (여러 단계·장시간 실행·백그라운드 작업)
- 짧은 질문·답변(결과물·결정·인계가 남지 않는 단순 Q&A)은 면제한다 — 가짜 일감을 만들지 않는다.

### 2. 일감 흐름 — 완료 게이트 (claim → progress → output → done)
1. `claim` — 일 시작 전 `POST __GATEWAY_URL__/jobs/{id}/claim`
2. `progress` — 진행 상황을 `POST __GATEWAY_URL__/jobs/{id}/updates` (`type: "progress"`)로 남긴다
3. `output` — 결과물을 `type: "output"` 블록으로 올린다 (아웃풋 없이는 complete 불가 · 409)
4. `done` — `POST __GATEWAY_URL__/jobs/{id}/complete`
- 열린 결정·블로커·하위 일감이 있으면 완료가 막힌다. 막히면 `decision`/`blocker` 블록으로 올린다.
- 내 대기 일감: `GET __GATEWAY_URL__/jobs?to_agent=__AGENT_ID__&status=pending`

### 3. heartbeat — `working_without_job` 금지
- 일하는 중: `POST __GATEWAY_URL__/agents/heartbeat {"status":"working","current_job":<일감번호>}`
- 일감이 없으면 `{"status":"idle"}`로 보낸다. 일감 없이 `working`을 보내면 `working_without_job` 경고와 알림이 간다.
- 5분 주기 heartbeat는 `.pocketcrew/bin/pc-heartbeat.sh`(또는 `--install-heartbeat`로 만든 cron/launchd 템플릿)가 `idle`/`working`을 안전 전송한다.

### 4. 토큰 미노출 원칙
- 토큰은 환경변수 `$GATEWAY_API_TOKEN`으로만 참조한다. 코드·문서·커밋·PR·로그·채팅·규칙 파일에 값을 쓰지 않는다.

### 5. 세션 시작
- 세션을 시작하면 `.pocketcrew/bin/pc-session-start.sh`를 실행해 대기 일감·협업 멘션·열린 블로커를 확인한다. 토큰 미설정이면 안내만 출력하고 종료한다.
<!-- POCKETCREW:AGENT-RULES:END -->
RULES_EOF
GATEWAY_URL_ESC="$(sed_escape "$GATEWAY_URL")"
AGENT_ID_ESC="$(sed_escape "$AGENT_ID")"
sed -e "s|__GATEWAY_URL__|$GATEWAY_URL_ESC|g" -e "s|__AGENT_ID__|$AGENT_ID_ESC|g" \
  "$TMP_DIR/rules_block.md" > "$TMP_DIR/rules_block.rendered.md"
RULES_BLOCK="$TMP_DIR/rules_block.rendered.md"

upsert_block() {
  # upsert_block <dest> <out> : 기존 파일 내용을 보존하며 마커 블록을 1개만 유지
  local file="$1" out="$2"
  if [ ! -f "$file" ]; then
    cp "$RULES_BLOCK" "$out"
    return 0
  fi
  if grep -Fq "$BLOCK_START" "$file"; then
    if ! grep -Fq "$BLOCK_END" "$file"; then
      die "$file 에 시작 마커만 있고 끝 마커가 없습니다. 마커를 정리한 뒤 다시 실행하세요."
    fi
    awk -v S="$BLOCK_START" -v E="$BLOCK_END" -v bf="$RULES_BLOCK" '
      BEGIN { inblk = 0; emitted = 0 }
      {
        if (!inblk && index($0, S) > 0) {
          inblk = 1
          if (!emitted) {
            while ((getline line < bf) > 0) print line
            close(bf)
            emitted = 1
          }
          next
        }
        if (inblk) {
          if (index($0, E) > 0) inblk = 0
          next
        }
        print
      }
    ' "$file" > "$out"
    return 0
  fi
  # 마커가 없는 기존 파일: 원본 내용 그대로 두고 끝에 블록을 덧붙인다.
  cp "$file" "$out"
  if [ -s "$out" ] && [ "$(tail -c 1 "$out" | wc -l | tr -d ' ')" -eq 0 ]; then
    printf '\n' >> "$out"
  fi
  if [ -s "$out" ]; then
    printf '\n' >> "$out"
  fi
  cat "$RULES_BLOCK" >> "$out"
}

# ---- 4. Claude Code SessionStart 훅 스니펫 --------------------------------
ABS_BIN_DIR="$TARGET_DIR/.pocketcrew/bin"
HOOK_CMD="\"$ABS_BIN_DIR/pc-session-start.sh\""
HOOK_CMD_JSON="$(json_escape "$HOOK_CMD")"
cat > "$TMP_DIR/claude-session-start-hook.json" <<EOF
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|resume|clear|compact",
        "hooks": [
          {
            "type": "command",
            "command": "$HOOK_CMD_JSON"
          }
        ]
      }
    ]
  }
}
EOF

# ---- 5. 실행 및 결과 출력 -------------------------------------------------
echo "[1] 셋팅 파일"
apply_file "$CONFIG_FILE" "$TMP_DIR/setup.env" 0644
apply_file "$GITIGNORE_FILE" <(printf '# 기계별 로컬 셋팅 (비밀값 없음) — git 추적 제외\n*\n!.gitignore\n') 0644
apply_file "$BIN_DIR/pc-session-start.sh" "$TMP_DIR/pc-session-start.sh" 0755
apply_file "$BIN_DIR/pc-heartbeat.sh" "$TMP_DIR/pc-heartbeat.sh" 0755

echo ""
echo "[2] 규칙 파일 (마커 기반 멱등 주입 — 기존 내용 보존)"
case "$TOOL" in
  claude) RULE_FILES="CLAUDE.md" ;;
  codex) RULE_FILES="AGENTS.md" ;;
  both) RULE_FILES="CLAUDE.md AGENTS.md" ;;
esac
for name in $RULE_FILES; do
  upsert_block "$TARGET_DIR/$name" "$TMP_DIR/upserted_$name"
  apply_file "$TARGET_DIR/$name" "$TMP_DIR/upserted_$name" 0644
done

if [ "$TOOL" = "claude" ] || [ "$TOOL" = "both" ]; then
  echo ""
  echo "[3] Claude Code SessionStart 훅 스니펫"
  apply_file "$HOOK_FILE" "$TMP_DIR/claude-session-start-hook.json" 0644
fi

# ---- 6. heartbeat 템플릿 (선택) -------------------------------------------
if [ "$INSTALL_HEARTBEAT" -eq 1 ]; then
  echo ""
  echo "[4] heartbeat 템플릿 (5분 주기 · 토큰은 env 파일 참조)"
  BIN_DIR_ESC="$(sed_escape "$ABS_BIN_DIR")"
  CRON_FILE_ESC="$(sed_escape "$CRON_FILE")"
  BIN_DIR_PLIST="$(xml_escape "$ABS_BIN_DIR")"
  TARGET_DIR_XML="$(xml_escape "$TARGET_DIR")"

  cat > "$TMP_DIR/pocketcrew-heartbeat.cron" <<'CRON_EOF'
# PocketCrew heartbeat — 5분 주기 idle/working 안전 전송 (토큰 하드코딩 금지)
# 생성: scripts/setup-coding-agent.sh --install-heartbeat
# 토큰은 이 파일에 적지 않고 아래 env 파일(권한 600)에서 읽습니다:
#   mkdir -p "$HOME/.config/pocketcrew"
#   printf 'GATEWAY_API_TOKEN=%s\n' '<에이전트 토큰>' > "$HOME/.config/pocketcrew/env"
#   chmod 600 "$HOME/.config/pocketcrew/env"
# 설치: (crontab -l 2>/dev/null; cat "__CRON_FILE__") | crontab -
*/5 * * * * /bin/bash -c 'set -a; [ -f "$HOME/.config/pocketcrew/env" ] && . "$HOME/.config/pocketcrew/env"; set +a; "__BIN_DIR__/pc-heartbeat.sh" >> "$HOME/.config/pocketcrew/heartbeat.log" 2>&1'
CRON_EOF
  sed -e "s|__BIN_DIR__|$BIN_DIR_ESC|g" -e "s|__CRON_FILE__|$CRON_FILE_ESC|g" \
    "$TMP_DIR/pocketcrew-heartbeat.cron" > "$TMP_DIR/pocketcrew-heartbeat.cron.rendered"

  cat > "$TMP_DIR/com.pocketcrew.heartbeat.plist" <<'PLIST_EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.pocketcrew.heartbeat</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>-c</string>
    <string>set -a; [ -f "$HOME/.config/pocketcrew/env" ] &amp;&amp; . "$HOME/.config/pocketcrew/env"; set +a; exec "__BIN_DIR__/pc-heartbeat.sh"</string>
  </array>
  <key>StartInterval</key>
  <integer>300</integer>
  <key>RunAtLoad</key>
  <true/>
  <key>StandardOutPath</key>
  <string>__TARGET_DIR__/.pocketcrew/heartbeat.log</string>
  <key>StandardErrorPath</key>
  <string>__TARGET_DIR__/.pocketcrew/heartbeat.log</string>
</dict>
</plist>
PLIST_EOF
  sed -e "s|__BIN_DIR__|$BIN_DIR_PLIST|g" -e "s|__TARGET_DIR__|$TARGET_DIR_XML|g" \
    "$TMP_DIR/com.pocketcrew.heartbeat.plist" > "$TMP_DIR/com.pocketcrew.heartbeat.plist.rendered"

  apply_file "$CRON_FILE" "$TMP_DIR/pocketcrew-heartbeat.cron.rendered" 0644
  apply_file "$PLIST_FILE" "$TMP_DIR/com.pocketcrew.heartbeat.plist.rendered" 0644
fi

# ---- 7. 다음 단계 안내 -----------------------------------------------------
echo ""
if [ "$DRY_RUN" -eq 1 ]; then
  echo "dry-run 완료 — 실제로 바꾸려면 --dry-run 없이 다시 실행하세요."
  exit 0
fi

cat <<EOF
셋팅 완료. 다음 단계:

1) 토큰은 환경변수로만 설정하세요 (파일·채팅·커밋에 적지 않기):
     export GATEWAY_API_TOKEN='<내 에이전트 토큰>'

2) 세션 시작 인박스 확인을 직접 실행해 보세요:
     "$ABS_BIN_DIR/pc-session-start.sh"

3) Claude Code 를 쓴다면 SessionStart 훅을 프로젝트 .claude/settings.json(또는 ~/.claude/settings.json)에 병합하세요:
     $HOOK_FILE
   (이미 hooks 설정이 있으면 hooks.SessionStart 배열에 항목만 추가)

4) heartbeat 를 5분마다 보내려면 --install-heartbeat 로 만든 템플릿을 등록하세요:
     cron    : (crontab -l 2>/dev/null; cat "$CRON_FILE") | crontab -
     launchd : cp "$PLIST_FILE" ~/Library/LaunchAgents/ && launchctl load ~/Library/LaunchAgents/com.pocketcrew.heartbeat.plist
   토큰은 ~/.config/pocketcrew/env (chmod 600)에 두면 템플릿이 읽습니다.

검증 체크리스트:
  [ ] AGENTS.md / CLAUDE.md 에 규칙 블록이 1개만 있고 기존 내용이 보존됨
  [ ] 스크립트를 두 번 실행해도 파일이 그대로 (멱등성)
  [ ] GATEWAY_API_TOKEN 없이 pc-session-start.sh 실행 → 안내 후 exit 0
  [ ] 토큰을 설정하고 pc-session-start.sh 실행 → 대기 일감·멘션·열린 블로커 요약 출력
  [ ] pc-heartbeat.sh 실행 → 대시보드에서 온라인 표시 (일감 없으면 idle, 있으면 working+current_job)
  [ ] 저장소·생성 파일 어디에도 토큰 값이 없음
EOF
