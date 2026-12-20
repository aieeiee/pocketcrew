#!/usr/bin/env bash
# PocketCrew heartbeat 헬퍼 — 한 번 실행에 한 번 전송 (cron/launchd 5분 주기용)
#
# 안전 전송 규칙:
#   - 내 running 일감이 있으면 {"status":"working","current_job":<일감번호>}
#   - 없으면 {"status":"idle"} — 일감 없이 working을 보내지 않는다 (working_without_job 금지)
#   - 토큰은 환경변수 $GATEWAY_API_TOKEN 으로만 읽는다. cron/launchd 템플릿에도 토큰을 보고 쓰지 않는다.
#     (cron 은 ~/.config/pocketcrew/env 를 source 해서 GATEWAY_API_TOKEN 을 환경변수로 넣는다)
#
# 설정은 아래 순서로 읽는다(환경변수가 설정 파일보다 우선):
#   1) 환경변수 POCKETCREW_AGENT_ID / POCKETCREW_GATEWAY_URL (또는 AGENT_ID / GATEWAY_URL)
#   2) POCKETCREW_CONFIG 로 지정한 파일
#   3) 이 스크립트 옆 ../setup.env (.pocketcrew/bin 에 복사된 경우)
#   4) 현재 폴더 .pocketcrew/setup.env
#
# 사용:
#   GATEWAY_API_TOKEN=... POCKETCREW_AGENT_ID=my-agent POCKETCREW_GATEWAY_URL=http://127.0.0.1:8787 \
#     ./scripts/pc-heartbeat.sh
set -uo pipefail

usage() {
  sed -n '2,21p' "${BASH_SOURCE[0]}" | sed -e 's/^# \{0,1\}//'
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
  echo "[PocketCrew heartbeat] 에이전트 id가 설정되지 않아 전송을 건너뜁니다. (POCKETCREW_AGENT_ID)" >&2
  exit 0
fi

if [ -z "${GATEWAY_API_TOKEN:-}" ]; then
  cat >&2 <<'EOF'
[PocketCrew heartbeat] GATEWAY_API_TOKEN이 설정되지 않아 전송을 건너뜁니다.
  셸: export GATEWAY_API_TOKEN='<내 에이전트 토큰>'
  cron/launchd: ~/.config/pocketcrew/env (권한 600)에 GATEWAY_API_TOKEN=... 을 두면 템플릿이 읽습니다.
EOF
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[PocketCrew heartbeat] python3가 없어 전송을 건너뜁니다." >&2
  exit 1
fi

export POCKETCREW_GATEWAY_URL="$GATEWAY_URL"
export POCKETCREW_AGENT_ID="$AGENT_ID"

python3 - <<'PY'
import gzip
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

base = os.environ.get("POCKETCREW_GATEWAY_URL", "").rstrip("/")
agent = os.environ.get("POCKETCREW_AGENT_ID", "")
token = os.environ.get("GATEWAY_API_TOKEN", "")
try:
    timeout = float(os.environ.get("POCKETCREW_HTTP_TIMEOUT", "15") or "15")
except ValueError:
    timeout = 15.0


def request(method, path, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": "Bearer " + token,
        "User-Agent": "pocketcrew-coding-agent/1.0",
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read()
            if res.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            try:
                return res.status, json.loads((raw or b"{}").decode("utf-8", "replace"))
            except ValueError:
                return res.status, {}
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b""
        try:
            if exc.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            payload = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:  # noqa: BLE001
            payload = {}
        return exc.code, payload
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": str(exc) or exc.__class__.__name__}


q = urllib.parse.quote(agent, safe="")
status, payload = request("GET", "/jobs?to_agent=%s&status=running&limit=10" % q)
if status != 200:
    err = payload.get("error") if isinstance(payload, dict) else ""
    print("[PocketCrew heartbeat] 실패: running 일감 조회 HTTP %s %s" % (status or "ERR", err or ""), file=sys.stderr)
    sys.exit(1)

job_id = None
for job in (payload.get("jobs") or []):
    try:
        job_id = int(job.get("id"))
        break
    except (TypeError, ValueError):
        continue

beat = {"status": "working", "current_job": job_id} if job_id is not None else {"status": "idle"}
status, payload = request("POST", "/agents/heartbeat", beat)
if status != 200:
    err = payload.get("error") if isinstance(payload, dict) else ""
    print("[PocketCrew heartbeat] 실패: heartbeat HTTP %s %s" % (status or "ERR", err or ""), file=sys.stderr)
    sys.exit(1)

if job_id is not None:
    print("[PocketCrew heartbeat] working (#%s)" % job_id)
else:
    print("[PocketCrew heartbeat] idle")

if isinstance(payload, dict) and payload.get("warning"):
    print("[PocketCrew heartbeat] warning: %s" % payload.get("warning"), file=sys.stderr)
sys.exit(0)
PY
exit $?
