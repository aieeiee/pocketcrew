"""코딩 에이전트 셋팅 자동화(#886) 회귀 테스트.

대상:
- ``scripts/setup-coding-agent.sh`` — 규칙 파일(AGENTS.md/CLAUDE.md) 마커 주입,
  멱등성, 기존 내용 보존, --dry-run, --tool 선택, heartbeat 템플릿 생성
- ``scripts/pc-session-start.sh`` — 세션 시작 인박스 요약, 토큰 미설정 안내(exit 0)
- ``scripts/pc-heartbeat.sh`` — 안전한 working/idle heartbeat (working_without_job 금지)
"""
import http.server
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "scripts" / "setup-coding-agent.sh"
SESSION_START = ROOT / "scripts" / "pc-session-start.sh"
HEARTBEAT = ROOT / "scripts" / "pc-heartbeat.sh"

START_MARKER = "<!-- POCKETCREW:AGENT-RULES:START -->"
END_MARKER = "<!-- POCKETCREW:AGENT-RULES:END -->"
FAKE_TOKEN = "test-token-not-a-real-secret-123"


class MockGateway:
    """작은 인메모리 게이트웨이 mock — 요청 기록 + 고정 JSON 응답."""

    def __init__(self):
        self.requests = []
        self.heartbeats = []
        self.force_status = None  # int: 모든 요청에 이 상태코드를 돌려줌
        self.pending_jobs = []
        self.running_jobs = []
        self.recent_jobs = []
        self.messages = []
        self.rooms = []
        state = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, method):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = None
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        body = None
                state.requests.append({
                    "method": method, "path": parsed.path, "query": qs,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                })
                if state.force_status is not None:
                    return self._send(state.force_status, {"error": "unauthorized"})
                if method == "GET" and parsed.path == "/jobs":
                    status = (qs.get("status") or [None])[0]
                    if status == "pending":
                        jobs = state.pending_jobs
                    elif status == "running":
                        jobs = state.running_jobs
                    else:
                        jobs = state.recent_jobs
                    return self._send(200, {"jobs": jobs})
                if method == "GET" and parsed.path == "/collab/messages":
                    return self._send(200, {"messages": state.messages})
                if method == "GET" and parsed.path == "/rooms":
                    return self._send(200, {"rooms": state.rooms, "me": "test-agent"})
                if method == "POST" and parsed.path == "/agents/heartbeat":
                    state.heartbeats.append(body or {})
                    return self._send(200, {"ok": True, "agent": "test-agent"})
                return self._send(404, {"error": "not found"})

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class CodingAgentSetupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)

    # -- helpers ---------------------------------------------------------
    def clean_env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("POCKETCREW_")
               and k not in ("GATEWAY_API_TOKEN", "AGENT_ID", "GATEWAY_URL")}
        env.update(extra)
        return env

    def run_setup(self, *args, env=None, cwd=None):
        return subprocess.run(
            ["bash", str(SETUP), *args],
            cwd=str(cwd or self.tmp), env=env or self.clean_env(),
            capture_output=True, text=True, timeout=60)

    def run_script(self, script, *args, env=None, cwd=None):
        return subprocess.run(
            ["bash", str(script), *args],
            cwd=str(cwd or self.tmp), env=env or self.clean_env(),
            capture_output=True, text=True, timeout=60)

    def snapshot(self, root):
        root = Path(root)
        out = {}
        for p in sorted(root.rglob("*")):
            if p.is_file():
                out[str(p.relative_to(root))] = p.read_bytes()
        return out

    # -- 1. 스크립트 기본 조건 --------------------------------------------
    def test_scripts_exist_executable_and_pass_bash_syntax(self):
        for path in (SETUP, SESSION_START, HEARTBEAT):
            self.assertTrue(path.is_file(), f"{path} missing")
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR,
                            f"{path} is not executable")
            first = path.read_text(encoding="utf-8").splitlines()[0]
            self.assertEqual(first, "#!/usr/bin/env bash", path)
            res = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)

    # -- 2. 신규 프로젝트 생성 + 규칙 내용 --------------------------------
    def test_setup_creates_project_with_rules_block(self):
        target = self.tmp / "new-project"
        res = self.run_setup(
            "--agent-id", "test-agent",
            "--gateway-url", "http://127.0.0.1:8787",
            "--target-dir", str(target),
            "--tool", "both",
            "--install-heartbeat")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(target.is_dir())
        for name in ("CLAUDE.md", "AGENTS.md"):
            text = (target / name).read_text(encoding="utf-8")
            self.assertEqual(text.count(START_MARKER), 1, name)
            self.assertEqual(text.count(END_MARKER), 1, name)
            for needle in (
                "경유 의무", "짧은 질문", "claim", "progress", "output", "done",
                "working_without_job", "$GATEWAY_API_TOKEN",
                "test-agent", "http://127.0.0.1:8787",
            ):
                self.assertIn(needle, text, f"{name} missing {needle!r}")
        # 헬퍼 스크립트·설정은 복사되지만 토큰 값은 어디에도 없다
        for rel in (".pocketcrew/setup.env", ".pocketcrew/bin/pc-session-start.sh",
                    ".pocketcrew/bin/pc-heartbeat.sh",
                    ".pocketcrew/claude-session-start-hook.json"):
            self.assertTrue((target / rel).is_file(), rel)
            self.assertNotIn(FAKE_TOKEN, (target / rel).read_text(encoding="utf-8"))
        self.assertTrue((target / ".pocketcrew/bin/pc-session-start.sh")
                        .stat().st_mode & stat.S_IXUSR)
        self.assertTrue((target / ".pocketcrew/bin/pc-heartbeat.sh")
                        .stat().st_mode & stat.S_IXUSR)
        hook = json.loads((target / ".pocketcrew/claude-session-start-hook.json")
                          .read_text(encoding="utf-8"))
        cmd = hook["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        self.assertIn(".pocketcrew/bin/pc-session-start.sh", cmd)
        env_text = (target / ".pocketcrew/setup.env").read_text(encoding="utf-8")
        self.assertIn("POCKETCREW_AGENT_ID='test-agent'", env_text)
        self.assertIn("POCKETCREW_GATEWAY_URL='http://127.0.0.1:8787'", env_text)
        self.assertNotIn("GATEWAY_API_TOKEN=", env_text)

    # -- 3. 기존 파일 보존 + 2회 실행 멱등성 ------------------------------
    def test_existing_files_preserved_and_idempotent(self):
        target = self.tmp / "existing"
        target.mkdir()
        original_agents = "# My AGENTS\n\n- keep me exactly\n"
        original_claude = "My CLAUDE note (no trailing newline)"
        (target / "AGENTS.md").write_text(original_agents, encoding="utf-8")
        (target / "CLAUDE.md").write_text(original_claude, encoding="utf-8")
        args = ("--agent-id", "test-agent", "--gateway-url", "http://127.0.0.1:8787",
                "--target-dir", str(target), "--tool", "both", "--install-heartbeat")

        first = self.run_setup(*args)
        self.assertEqual(first.returncode, 0, first.stderr)
        agents_after_1 = (target / "AGENTS.md").read_text(encoding="utf-8")
        claude_after_1 = (target / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn(original_agents.strip(), agents_after_1)
        self.assertIn(original_claude, claude_after_1)
        self.assertEqual(agents_after_1.count(START_MARKER), 1)
        self.assertEqual(claude_after_1.count(START_MARKER), 1)
        snap1 = self.snapshot(target)

        second = self.run_setup(*args)
        self.assertEqual(second.returncode, 0, second.stderr)
        snap2 = self.snapshot(target)
        self.assertEqual(snap1, snap2, "second run changed files (not idempotent)")
        self.assertIn("변경 없음", second.stdout)
        self.assertEqual((target / "AGENTS.md").read_text(encoding="utf-8").count(START_MARKER), 1)
        self.assertEqual((target / "CLAUDE.md").read_text(encoding="utf-8").count(START_MARKER), 1)

        # 설정이 바뀌면 블록만 갱신되고 여전히 블록 1개, 기존 내용 보존
        third = self.run_setup(
            "--agent-id", "test-agent-2", "--gateway-url", "http://127.0.0.1:9999",
            "--target-dir", str(target), "--tool", "both", "--install-heartbeat")
        self.assertEqual(third.returncode, 0, third.stderr)
        agents_after_3 = (target / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(original_agents.strip(), agents_after_3)
        self.assertEqual(agents_after_3.count(START_MARKER), 1)
        self.assertEqual(agents_after_3.count(END_MARKER), 1)
        block = agents_after_3.split(START_MARKER)[1].split(END_MARKER)[0]
        self.assertIn("http://127.0.0.1:9999", block)
        self.assertIn("test-agent-2", block)
        self.assertNotIn("http://127.0.0.1:8787", block)

    # -- 4. --dry-run 무변경 ------------------------------------------------
    def test_dry_run_makes_no_changes(self):
        target = self.tmp / "dry"
        target.mkdir()
        (target / "AGENTS.md").write_text("keep\n", encoding="utf-8")
        before = self.snapshot(target)
        res = self.run_setup(
            "--agent-id", "test-agent", "--gateway-url", "http://127.0.0.1:8787",
            "--target-dir", str(target), "--tool", "both", "--install-heartbeat",
            "--dry-run")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("dry-run", res.stdout)
        self.assertEqual(before, self.snapshot(target), "--dry-run modified existing files")

        missing = self.tmp / "must-not-exist"
        res2 = self.run_setup(
            "--agent-id", "test-agent", "--gateway-url", "http://127.0.0.1:8787",
            "--target-dir", str(missing), "--tool", "both", "--install-heartbeat",
            "--dry-run")
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertFalse(missing.exists(), "--dry-run created target dir")

    # -- 5. --tool 선택 ------------------------------------------------------
    def test_tool_selection(self):
        target_claude = self.tmp / "claude-only"
        res = self.run_setup("--agent-id", "a", "--target-dir", str(target_claude),
                             "--tool", "claude")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((target_claude / "CLAUDE.md").is_file())
        self.assertFalse((target_claude / "AGENTS.md").exists())
        self.assertTrue((target_claude / ".pocketcrew/claude-session-start-hook.json").is_file())

        target_codex = self.tmp / "codex-only"
        res = self.run_setup("--agent-id", "a", "--target-dir", str(target_codex),
                             "--tool", "codex")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((target_codex / "AGENTS.md").is_file())
        self.assertFalse((target_codex / "CLAUDE.md").exists())
        self.assertFalse((target_codex / ".pocketcrew/claude-session-start-hook.json").exists())

        bad = self.run_setup("--agent-id", "a", "--target-dir", str(self.tmp / "bad"),
                             "--tool", "vim")
        self.assertEqual(bad.returncode, 2)
        self.assertFalse((self.tmp / "bad").exists())

    # -- 6. heartbeat 템플릿 --------------------------------------------------
    def test_heartbeat_templates_generated_without_token(self):
        target = self.tmp / "hb"
        res = self.run_setup("--agent-id", "test-agent",
                             "--gateway-url", "http://127.0.0.1:8787",
                             "--target-dir", str(target), "--tool", "both",
                             "--install-heartbeat")
        self.assertEqual(res.returncode, 0, res.stderr)
        cron = (target / ".pocketcrew/heartbeat/pocketcrew-heartbeat.cron").read_text(encoding="utf-8")
        plist = (target / ".pocketcrew/heartbeat/com.pocketcrew.heartbeat.plist").read_text(encoding="utf-8")
        self.assertIn("*/5 * * * *", cron)
        self.assertIn("pc-heartbeat.sh", cron)
        self.assertIn(".config/pocketcrew/env", cron)
        self.assertIn("GATEWAY_API_TOKEN", cron)
        self.assertNotIn(FAKE_TOKEN, cron)
        self.assertNotIn("Bearer ", cron)
        self.assertIn("<key>StartInterval</key>", plist)
        self.assertIn("<integer>300</integer>", plist)
        self.assertIn("pc-heartbeat.sh", plist)
        self.assertIn(".config/pocketcrew/env", plist)
        self.assertNotIn("Bearer ", plist)

    # -- 7. pc-session-start: 토큰 미설정 안내 + exit 0 ----------------------
    def test_session_start_without_token_exits_zero(self):
        target = self.tmp / "s1"
        self.run_setup("--agent-id", "test-agent", "--gateway-url", "http://127.0.0.1:9",
                       "--target-dir", str(target), "--tool", "both")
        script = target / ".pocketcrew/bin/pc-session-start.sh"
        res = subprocess.run(["bash", str(script)], cwd=str(target),
                             env=self.clean_env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("GATEWAY_API_TOKEN", res.stdout)
        self.assertIn("건너뜁니다", res.stdout)

        # 에이전트 id도 없을 때 (설정 파일이 없는 폴더에서)
        res2 = self.run_script(SESSION_START, cwd=self.tmp)
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn("에이전트 id", res2.stdout)

    # -- 8. pc-session-start: 모의 서버 인박스 요약 -------------------------
    def test_session_start_with_mock_server(self):
        mock = MockGateway()
        self.addCleanup(mock.close)
        mock.pending_jobs = [{"id": 101, "title": "결제 버그 수정", "to_agent": "test-agent"}]
        mock.running_jobs = [{"id": 102, "title": "릴리스 준비", "to_agent": "test-agent",
                              "updates": [{"id": 5, "type": "blocker", "status": "open",
                                           "agent": "test-agent", "title": "API 키 대기",
                                           "body": "주인 승인 필요"}]}]
        mock.recent_jobs = mock.running_jobs
        mock.messages = [
            {"id": 11, "from_agent": "mongsil", "to_agent": "test-agent",
             "body": "확인 부탁해요 @test-agent"},
            {"id": 12, "from_agent": "other", "to_agent": None,
             "body": "모두에게 공지"},
        ]
        mock.rooms = [{"id": 3, "name": "전체방", "mention_count": 0,
                       "mentioned_me": 2, "unread": 4}]

        target = self.tmp / "s2"
        self.run_setup("--agent-id", "test-agent", "--gateway-url", mock.url,
                       "--target-dir", str(target), "--tool", "both")
        script = target / ".pocketcrew/bin/pc-session-start.sh"
        env = self.clean_env(GATEWAY_API_TOKEN=FAKE_TOKEN)
        res = subprocess.run(["bash", str(script)], cwd=str(target), env=env,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.stdout
        self.assertIn("#101", out)
        self.assertIn("결제 버그 수정", out)
        self.assertIn("#102", out)
        self.assertIn("API 키 대기", out)
        self.assertIn("확인 부탁해요", out)
        self.assertIn("전체방", out)
        self.assertIn("멘션 2건", out)
        self.assertIn("열린 블로커 1건", out)
        self.assertNotIn(FAKE_TOKEN, out)
        self.assertTrue(mock.requests, "no requests reached mock server")
        for req in mock.requests:
            self.assertEqual(req["headers"].get("authorization"), "Bearer " + FAKE_TOKEN)
            self.assertIn("pocketcrew", req["headers"].get("user-agent", "").lower())

    # -- 9. pc-session-start: 401이어도 exit 0 ------------------------------
    def test_session_start_http_error_still_exits_zero(self):
        mock = MockGateway()
        self.addCleanup(mock.close)
        mock.force_status = 401
        res = self.run_script(
            SESSION_START, cwd=self.tmp,
            env=self.clean_env(GATEWAY_API_TOKEN=FAKE_TOKEN,
                               POCKETCREW_AGENT_ID="test-agent",
                               POCKETCREW_GATEWAY_URL=mock.url))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("HTTP 401", res.stdout)
        self.assertNotIn(FAKE_TOKEN, res.stdout)

    # -- 10. pc-heartbeat: working / idle 안전 전송 -------------------------
    def test_heartbeat_working_then_idle(self):
        mock = MockGateway()
        self.addCleanup(mock.close)
        mock.running_jobs = [{"id": 77, "title": "작업 중"}]
        env = self.clean_env(GATEWAY_API_TOKEN=FAKE_TOKEN,
                             POCKETCREW_AGENT_ID="test-agent",
                             POCKETCREW_GATEWAY_URL=mock.url)
        res = self.run_script(HEARTBEAT, cwd=self.tmp, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("working", res.stdout)
        self.assertEqual(mock.heartbeats[-1], {"status": "working", "current_job": 77})
        for req in mock.requests:
            self.assertEqual(req["headers"].get("authorization"), "Bearer " + FAKE_TOKEN)

        mock.running_jobs = []
        res2 = self.run_script(HEARTBEAT, cwd=self.tmp, env=env)
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn("idle", res2.stdout)
        self.assertEqual(mock.heartbeats[-1], {"status": "idle"})
        self.assertNotIn("current_job", mock.heartbeats[-1])

    # -- 11. pc-heartbeat: 토큰 미설정 → 전송 안 함 + exit 0 -----------------
    def test_heartbeat_without_token_skips_without_posting(self):
        mock = MockGateway()
        self.addCleanup(mock.close)
        res = self.run_script(
            HEARTBEAT, cwd=self.tmp,
            env=self.clean_env(POCKETCREW_AGENT_ID="test-agent",
                               POCKETCREW_GATEWAY_URL=mock.url))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("GATEWAY_API_TOKEN", res.stderr)
        self.assertEqual(mock.heartbeats, [])
        self.assertEqual(mock.requests, [])

    # -- 12. 토큰 하드코딩 0건 ------------------------------------------------
    def test_no_hardcoded_token_in_scripts_docs_or_generated_files(self):
        scanned = [
            SETUP, SESSION_START, HEARTBEAT,
            ROOT / "README.md",
            ROOT / "docs" / "coding-agent-setup.md",
            ROOT / "docs" / "SETUP.md",
            ROOT / "docs" / "harness.md",
            ROOT / "prompts" / "first-agent.md",
            ROOT / "llms.txt",
            ROOT / "skills" / "setup-guide" / "SKILL.md",
        ]
        real_token = os.environ.get("GATEWAY_API_TOKEN", "")
        for path in scanned:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            # "Bearer <16자 이상 토큰처럼 생긴 문자열>" 하드코딩 금지
            self.assertIsNone(
                re.search(r"Bearer\s+[A-Za-z0-9._~+/=-]{16,}", text),
                f"hardcoded-looking bearer token in {path}")
            if real_token and len(real_token) >= 8:
                # 실패 메시지에 토큰 값을 찍지 않는다
                self.assertNotIn(real_token, text, f"token value leaked into {path}")

        target = self.tmp / "gen"
        self.run_setup("--agent-id", "test-agent", "--gateway-url", "http://127.0.0.1:8787",
                       "--target-dir", str(target), "--tool", "both",
                       "--install-heartbeat")
        for rel, content in self.snapshot(target).items():
            text = content.decode("utf-8", "replace")
            self.assertIsNone(
                re.search(r"Bearer\s+[A-Za-z0-9._~+/=-]{16,}", text),
                f"hardcoded-looking bearer token in generated {rel}")
            if real_token and len(real_token) >= 8:
                self.assertNotIn(real_token, text, f"token value leaked into generated {rel}")

    # -- 13. 문서·가이드·연결 프롬프트 반영 ------------------------------------
    def test_docs_and_connection_prompt_reflect_setup(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("setup-coding-agent.sh", readme)
        self.assertIn("docs/coding-agent-setup.md", readme)
        self.assertIn("검증 체크리스트", readme)

        guide = (ROOT / "docs" / "coding-agent-setup.md").read_text(encoding="utf-8")
        for needle in ("--agent-id", "--gateway-url", "--target-dir", "--tool",
                       "--install-heartbeat", "--dry-run",
                       "SessionStart", "AGENTS.md", "CLAUDE.md",
                       "working_without_job", "$GATEWAY_API_TOKEN",
                       "검증 체크리스트", "경유 의무"):
            self.assertIn(needle, guide, f"coding-agent-setup.md missing {needle!r}")

        setup_doc = (ROOT / "docs" / "SETUP.md").read_text(encoding="utf-8")
        self.assertIn("coding-agent-setup.md", setup_doc)

        llms = (ROOT / "llms.txt").read_text(encoding="utf-8")
        self.assertIn("coding-agent-setup.md", llms)

        prompt = (ROOT / "prompts" / "first-agent.md").read_text(encoding="utf-8")
        self.assertIn("setup-coding-agent.sh", prompt)

        skill = (ROOT / "skills" / "setup-guide" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("setup-coding-agent.sh", skill)

        harness = (ROOT / "docs" / "harness.md").read_text(encoding="utf-8")
        self.assertIn("setup-coding-agent.sh", harness)

        dashboard = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("setup-coding-agent.sh", dashboard)


if __name__ == "__main__":
    unittest.main()
