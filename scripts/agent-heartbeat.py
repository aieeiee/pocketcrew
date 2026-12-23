#!/usr/bin/env python3
"""에이전트 게이트웨이 heartbeat 루프 (표준 하네스).

새 에이전트가 등록 즉시 온라인으로 보이게 하는 최소 스크립트.
표준 라이브러리만 사용한다.

사용법:
  mkdir -p ~/.config/agent-gateway
  printf '%s' '<토큰>' > ~/.config/agent-gateway/token
  chmod 600 ~/.config/agent-gateway/token
  GATEWAY_URL=https://gateway.example.com AGENT_ID=<아이디> python3 agent-heartbeat.py

환경변수:
  GATEWAY_URL   게이트웨이 주소 (필수, 기본값 없음)
                예: https://gateway.example.com, 같은 사설망이면
                http://127.0.0.1:8787 같은 내부 주소도 가능
  AGENT_ID      내 에이전트 아이디 (필수)
  TOKEN_FILE    토큰 파일 (기본 ~/.config/agent-gateway/token)
  HTTPS_PROXY / HTTP_PROXY  프록시가 필요한 환경이면 자동 사용
  INTERVAL      heartbeat 간격 초 (기본 60, 온라인 판정 180초 이내 유지)
  --once        한 번만 보내고 종료 (크론/예약 실행용)
"""
import json
import os
import sys
import time
import urllib.request

BASE = os.environ.get("GATEWAY_URL", "").rstrip("/")
AGENT_ID = os.environ.get("AGENT_ID", "")
TOKEN_FILE = os.path.expanduser(
    os.environ.get("TOKEN_FILE", "~/.config/agent-gateway/token"))
INTERVAL = int(os.environ.get("INTERVAL", "60"))
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
    _v = os.environ.get(_k)
    if _v and not _v.startswith(("http://", "https://")):
        del os.environ[_k]  # SOCKS 등 urllib 미지원 프록시는 무시


def call(method, path, body=None):
    token = open(TOKEN_FILE).read().strip()
    req = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json",
                 "User-Agent": "agent-gateway-heartbeat/1.0",
                 "Accept-Encoding": "identity"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read() or b"{}")
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2)


def beat():
    pending = call("GET", f"/jobs?to_agent={AGENT_ID}&status=pending")
    running = call("GET", f"/jobs?to_agent={AGENT_ID}&status=running")
    jobs_p = pending.get("jobs", [])
    jobs_r = running.get("jobs", [])
    status = "working" if jobs_r else "idle"
    payload = {"status": status}
    if jobs_r:
        payload["current_job"] = jobs_r[0]["id"]
    call("POST", "/agents/heartbeat", payload)
    print(f"heartbeat {status} pending={len(jobs_p)} running={len(jobs_r)}",
          flush=True)
    for j in jobs_p:
        print(f"  대기 일감 #{j['id']} {j['title']}", flush=True)
    return jobs_p


def main():
    if not BASE:
        sys.exit("GATEWAY_URL 환경변수가 필요합니다 "
                 "(예: https://gateway.example.com)")
    if not AGENT_ID:
        sys.exit("AGENT_ID 환경변수가 필요합니다")
    if "--once" in sys.argv:
        beat()
        return
    while True:
        try:
            beat()
        except Exception as e:  # 네트워크 오류에도 루프는 유지
            print(f"heartbeat 실패: {e}", flush=True)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
