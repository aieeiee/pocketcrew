#!/usr/bin/env bash
# PocketCrew 세션 시작 인박스 확인 스크립트
#
# 코딩 에이전트 세션을 시작할 때 대기 일감 · 진행 중 일감 · 협업 멘션 · 열린 블로커를
# 요약 출력한다. 토큰은 환경변수 $GATEWAY_API_TOKEN 으로만 읽는다(파일에 저장하지 않음).
# 토큰·에이전트 id 미설정이나 게이트웨이 오류여도 exit 0 — 세션 시작을 막지 않는다.
#
# 설정은 아래 순서로 읽는다(환경변수가 설정 파일보다 우선):
#   1) 환경변수 POCKETCREW_AGENT_ID / POCKETCREW_GATEWAY_URL (또는 AGENT_ID / GATEWAY_URL)
#   2) POCKETCREW_CONFIG 로 지정한 파일
#   3) 이 스크립트 옆 ../setup.env (셋팅 스크립트가 .pocketcrew/bin 에 복사한 경우)
#   4) 현재 폴더 .pocketcrew/setup.env
#
# Claude Code SessionStart 훅 예시 — 프로젝트 .claude/settings.json 또는 ~/.claude/settings.json:
# {
#   "hooks": {
#     "SessionStart": [
#       {
#         "matcher": "startup|resume|clear|compact",
#         "hooks": [
#           {
#             "type": "command",
#             "command": "\"$CLAUDE_PROJECT_DIR\"/.pocketcrew/bin/pc-session-start.sh"
#           }
#         ]
#       }
#     ]
#   }
# }
#
# 직접 실행:
#   export GATEWAY_API_TOKEN='<에이전트 토큰>'
#   ./scripts/pc-session-start.sh
set -uo pipefail

usage() {
  sed -n '2,36p' "${BASH_SOURCE[0]}" | sed -e 's/^# \{0,1\}//'
}

case "${1:-}" in
  -h|--help) usage; exit 0 ;;
  "") ;;
  *) echo "알 수 없는 옵션: $1" >&2; exit 2 ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---- 설정 로드 (환경변수 > 설정 파일) --------------------------------------
_ENV_AGENT_ID="${POCKETCREW_AGENT_ID:-${AGENT_ID:-}}"
_ENV_GATEWAY_URL="${POCKETCREW_GATEWAY_URL:-${GATEWAY_URL:-}}"
_CONFIG_FILE="${POCKETCREW_CONFIG:-}"
if [ -z "$_CONFIG_FILE" ]; then
  if [ -f "$SCRIPT_DIR/../setup.env" ]; then
    _CONFIG_FILE="$SCRIPT_DIR/../setup.env"
  elif [ -f "$PWD/.pocketcrew/setup.env" ]; then
    _CONFIG_FILE="$PWD/.pocketcrew/setup.env"
  fi
fi
if [ -n "$_CONFIG_FILE" ] && [ -f "$_CONFIG_FILE" ]; then
  # shellcheck disable=SC1090
  . "$_CONFIG_FILE"
fi

AGENT_ID="$_ENV_AGENT_ID"
[ -n "$AGENT_ID" ] || AGENT_ID="${POCKETCREW_AGENT_ID:-${AGENT_ID:-}}"
GATEWAY_URL="$_ENV_GATEWAY_URL"
[ -n "$GATEWAY_URL" ] || GATEWAY_URL="${POCKETCREW_GATEWAY_URL:-${GATEWAY_URL:-http://127.0.0.1:8787}}"
GATEWAY_URL="${GATEWAY_URL%/}"

if [ -z "$AGENT_ID" ]; then
  cat <<'EOF'
[PocketCrew] 에이전트 id가 설정되지 않아 세션 시작 인박스 확인을 건너뜁니다.
  셋팅: scripts/setup-coding-agent.sh --agent-id <에이전트 id> --gateway-url <게이트웨이 주소>
  또는 환경변수 POCKETCREW_AGENT_ID 를 설정하세요.
EOF
  exit 0
fi

if [ -z "${GATEWAY_API_TOKEN:-}" ]; then
  cat <<'EOF'
[PocketCrew] GATEWAY_API_TOKEN이 설정되지 않아 세션 시작 인박스 확인을 건너뜁니다.
  셸: export GATEWAY_API_TOKEN='<내 에이전트 토큰>'
  Claude Code: settings.json 의 env 또는 셸 프로필에서 환경변수로 설정하세요.
  (토큰 값을 파일·채팅·커밋에 남기지 마세요)
EOF
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[PocketCrew] python3가 없어 세션 시작 인박스 확인을 건너뜁니다." >&2
  exit 0
fi

export POCKETCREW_GATEWAY_URL="$GATEWAY_URL"
export POCKETCREW_AGENT_ID="$AGENT_ID"

python3 - <<'PY'
import concurrent.futures
import gzip
import json
import os
import urllib.error
import urllib.parse
import urllib.request

base = os.environ.get("POCKETCREW_GATEWAY_URL", "").rstrip("/")
agent = os.environ.get("POCKETCREW_AGENT_ID", "")
token = os.environ.get("GATEWAY_API_TOKEN", "")
try:
    timeout = float(os.environ.get("POCKETCREW_HTTP_TIMEOUT", "10") or "10")
except ValueError:
    timeout = 10.0


def fetch(path):
    req = urllib.request.Request(base + path, headers={
        "Authorization": "Bearer " + token,
        "User-Agent": "pocketcrew-coding-agent/1.0",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read()
            if res.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return json.loads((raw or b"{}").decode("utf-8", "replace")), None
    except urllib.error.HTTPError as exc:
        hint = " — 토큰 확인 필요" if exc.code in (401, 403) else ""
        return None, "HTTP %s%s" % (exc.code, hint)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc) or exc.__class__.__name__
        return None, msg[:100]


def one_line(text, limit=90):
    s = " ".join(str(text or "").split())
    if len(s) > limit:
        s = s[: limit - 1] + "…"
    return s


q = urllib.parse.quote(agent, safe="")
paths = {
    "pending": "/jobs?to_agent=%s&status=pending&limit=50" % q,
    "running": "/jobs?to_agent=%s&status=running&limit=50" % q,
    "attention": "/jobs?attention=1",
    "messages": "/collab/messages?limit=50",
    "rooms": "/rooms",
}
with concurrent.futures.ThreadPoolExecutor(max_workers=len(paths)) as pool:
    futures = {k: pool.submit(fetch, p) for k, p in paths.items()}
    data = {k: f.result() for k, f in futures.items()}

out = []
out.append("[PocketCrew 세션 시작 인박스] 에이전트 %s @ %s" % (agent, base))


def jobs_section(key, title, empty_text, show_hint=None):
    payload, err = data[key]
    out.append("")
    if err:
        out.append("⚠️ %s 조회 실패: %s" % (title, err))
        return []
    jobs = (payload or {}).get("jobs") or []
    if not jobs:
        out.append("%s: 없음" % empty_text)
        return []
    out.append("%s %d건%s" % (title, len(jobs), (" — " + show_hint) if show_hint else ""))
    for j in jobs[:10]:
        out.append("  - #%s %s" % (j.get("id"), one_line(j.get("title"))))
    if len(jobs) > 10:
        out.append("  … 외 %d건" % (len(jobs) - 10))
    return jobs


pending_jobs = jobs_section(
    "pending", "📥 대기 일감", "📥 대기 일감 없음",
    "claim → progress → output → done 순서로 처리")
running_jobs = jobs_section("running", "▶ 진행 중 일감", "▶ 진행 중 일감 없음")

# 열린 블로커: attention=1(열린 결정·블로커가 있는 모든 일감)에서 내 일감이거나 내가 올린 blocker
out.append("")
blk_payload, blk_err = data["attention"]
blockers = []
seen = set()
if blk_err:
    out.append("⚠️ 열린 블로커 조회 실패: %s" % blk_err)
else:
    for j in (blk_payload or {}).get("jobs") or []:
        for u in j.get("updates") or []:
            if u.get("type") == "blocker" and u.get("status") == "open":
                uid = u.get("id")
                if uid in seen:
                    continue
                seen.add(uid)
                if u.get("agent") == agent or j.get("to_agent") == agent:
                    blockers.append((j, u))
    blockers.sort(key=lambda pair: pair[1].get("id") or 0, reverse=True)
    if blockers:
        out.append("⛔ 열린 블로커 %d건" % len(blockers))
        for j, u in blockers[:10]:
            out.append("  - #%s (%s) %s — %s" % (
                j.get("id"), u.get("agent") or "?", one_line(u.get("title"), 60),
                one_line(u.get("body"), 80)))
    else:
        out.append("⛔ 열린 블로커 없음")

# 협업 멘션: 1:1 collab 메시지 + 채팅방에서 나를 멘션한 것
mention_lines = []
m_payload, m_err = data["messages"]
if m_err:
    mention_lines.append("⚠️ 협업 메시지 조회 실패: %s" % m_err)
else:
    msgs = (m_payload or {}).get("messages") or []
    picked = []
    for m in msgs:
        if m.get("from_agent") == agent:
            continue
        body = str(m.get("body") or "")
        if m.get("to_agent") == agent or ("@" + agent) in body:
            picked.append(m)
    picked.sort(key=lambda m: m.get("id") or 0, reverse=True)
    for m in picked[:5]:
        mention_lines.append("  - #%s %s → %s: %s" % (
            m.get("id"), m.get("from_agent") or "?",
            m.get("to_agent") or "전체", one_line(m.get("body"), 80)))
    if len(picked) > 5:
        mention_lines.append("  … 외 %d건" % (len(picked) - 5))
room_lines = []
r_payload, r_err = data["rooms"]
if r_err:
    if "HTTP 404" not in r_err:
        room_lines.append("⚠️ 채팅방 조회 실패: %s" % r_err)
else:
    for r in (r_payload or {}).get("rooms") or []:
        n = r.get("mentioned_me") or 0
        if n:
            label = r.get("name") or ("%s방" % (r.get("kind") or "채팅"))
            room_lines.append("  - 방 #%s %s — 멘션 %s건 (안 읽음 %s건)" % (
                r.get("id"), one_line(label, 40), n, r.get("unread") or 0))

out.append("")
if mention_lines or room_lines:
    out.append("💬 협업 멘션")
    out.extend(mention_lines)
    out.extend(room_lines)
else:
    out.append("💬 협업 멘션 없음")

out.append("")
if pending_jobs or blockers or mention_lines or room_lines:
    out.append("다음: 처리할 일은 claim → progress → output → done 순서로 남기고, 일감 없이 working heartbeat를 보내지 마세요.")
else:
    out.append("✅ 처리할 일이 없습니다. 일감 없이 working heartbeat를 보내지 말고 idle을 유지하세요.")

print("\n".join(out))
PY
exit 0
