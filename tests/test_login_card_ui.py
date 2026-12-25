"""Browser check of the #951 pre-login card copy (parent #940, spec #950 §2).

Optional: runs only where the Python playwright package and a Chromium build
are available, otherwise it is skipped.

  PLAYWRIGHT_BROWSERS_PATH=... LD_LIBRARY_PATH=... \\
    GW_TEST_SHOTS=/path python3 -m unittest tests.test_login_card_ui

Starts an isolated gateway (temporary DB, test tokens) and opens the real
dashboard.html in Chromium with no stored login at desktop (1280x800) and
phone (390x844):

  logged-out login card -> service intro at the top, easy terms (no
  '주인 기기' / '주인 승인'), limited auto-login condition / approval-place
  guidance, separate first-installer and code-participant next steps -> click
  "📱 연결 코드 받기" -> 6-digit code, existing 3-step approval list and the
  next steps stay visible -> no page errors, no horizontal overflow.
"""
import json
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import gateway

try:
    from playwright.sync_api import sync_playwright
except Exception as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PW_IMPORT_ERROR = str(exc)
else:
    _PW_IMPORT_ERROR = ""

TOKEN = "tok-ui-951-owner"
SHOTS = os.environ.get("GW_TEST_SHOTS", "")

INTRO = "PocketCrew — 내 AI 팀원의 할 일과 결정을 한곳에서 보는 공간이에요."
TAILNET = ("자동 로그인이 설정된 환경에서만 서버의 승인 화면을 이용할 수 있어요. "
           "그 화면이 열리지 않으면 서버 관리자에게 승인 가능한 기기/접속 경로를 확인해 주세요.")
APPROVE = ("코드는 이미 로그인된 내 기기나, 자동 로그인이 설정된 환경에서 연 승인 화면의 "
           "'내 결정 대기' 맨 위 승인 카드에서 승인해요.")
FIRST_INSTALLER = ("처음 설치하셨다면, 자동 로그인이 설정된 환경에서 연 승인 화면이 있어야 "
                   "이 기기의 코드를 승인할 수 있어요. 그런 화면이 없으면 서버 관리자에게 "
                   "승인 가능한 기기나 접속 경로를 확인해 주세요.")
PARTICIPANT = ("코드를 전달받으셨다면, 코드를 준 사람에게 승인 카드에서 승인해 달라고 하세요. "
               "승인되는 순간 이 화면이 자동으로 바뀌어요. 이 창은 닫지 마세요.")


class QuietHandler(gateway.Handler):
    def log_message(self, *_args):
        pass


_PW_STATUS = None


def _playwright_status():
    global _PW_STATUS
    if _PW_STATUS is None:
        if sync_playwright is None:
            _PW_STATUS = (False, "python playwright not available: " + _PW_IMPORT_ERROR)
        else:
            try:
                with sync_playwright() as pw:
                    b = pw.chromium.launch()
                    b.close()
                _PW_STATUS = (True, "")
            except Exception as exc:  # noqa: BLE001 - optional browser stack
                _PW_STATUS = (False, "chromium unavailable: " + str(exc)[:200])
    return _PW_STATUS


def _norm(text):
    return re.sub(r"\s+", " ", text or "").strip()


class LoginCardUiTest(unittest.TestCase):
    def setUp(self):
        ok, why = _playwright_status()
        if not ok:
            self.skipTest(why)
        temp = tempfile.TemporaryDirectory(prefix="gw-login951-ui-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.data_dir = base / "data"
        self.data_dir.mkdir()
        self.tokens_path = self.data_dir / "tokens.json"
        self.tokens_path.write_text(json.dumps({
            "owner": TOKEN, "pickle": "tok-ui-951-pickle"}))
        patches = (
            patch.object(gateway, "DB_PATH", self.data_dir / "gateway.db"),
            patch.object(gateway, "TOKENS_PATH", self.tokens_path),
            patch.object(gateway, "SESSION_SECRET_PATH", None),
            patch.object(gateway, "DEMO", False),
            patch.dict(os.environ, {"GW_OWNER_CIDRS": "", "GW_DATA_DIR": "",
                                    "GW_NOTIFY_CMD": "", "GW_NOTIFY_WEBHOOK": "",
                                    "GW_AUTOMATION": "0"}),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        gateway.init_db()
        with gateway.db() as conn:
            ts = gateway.now_iso()
            conn.execute(
                "INSERT OR IGNORE INTO agents(id,name,status,last_seen)"
                " VALUES(?,?,'idle',?)", ("owner", "또우", ts))
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0),
                                                  QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    # -- HTTP helper --------------------------------------------------------
    def _api(self, path):
        req = Request(self.url + path,
                      headers={"Authorization": f"Bearer {TOKEN}"})
        try:
            with urlopen(req, timeout=20) as res:
                return res.status, json.loads(res.read() or b"{}")
        except HTTPError as res:
            with res:
                return res.code, json.loads(res.read() or b"{}")

    def test_desktop_login_card(self):
        self._run_flow({"width": 1280, "height": 800}, "desktop")

    def test_phone_login_card(self):
        self._run_flow({"width": 390, "height": 844}, "phone")

    def _run_flow(self, viewport, prefix):
        shots = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                self._drive(browser, viewport, prefix, shots)
            finally:
                browser.close()
        self.assertTrue(shots or not SHOTS, "screenshots were requested")

    def _drive(self, browser, viewport, prefix, shots):
        ctx = browser.new_context(viewport=viewport)
        page = ctx.new_page()
        errors = []

        def shot(name):
            if SHOTS:
                Path(SHOTS).mkdir(parents=True, exist_ok=True)
                path = Path(SHOTS) / f"{prefix}-{name}.png"
                page.screenshot(path=str(path), full_page=True)
                shots.append(str(path))

        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("dialog", lambda d: d.accept())
        ctx.add_init_script(
            "try{localStorage.removeItem('gw_token');}catch(e){}"
            "window.__csp=[];document.addEventListener('securitypolicyviolation',"
            " e => window.__csp.push(e.violatedDirective||'csp'));")
        page.goto(self.url + "/", wait_until="load", timeout=45000)
        page.wait_for_selector("#login-overlay .login-card", timeout=15000)
        page.wait_for_function(
            "() => document.querySelector('#login-overlay .login-card')"
            ".innerText.includes('PocketCrew')", timeout=10000)

        def card_text():
            return _norm(page.inner_text("#login-overlay .login-card"))

        text = card_text()
        # 1) Service intro line at the top of the card, exactly once.
        self.assertIn(INTRO, text)
        self.assertEqual(text.count(INTRO), 1)
        self.assertLess(text.index("PocketCrew 로그인"), text.index(INTRO))
        self.assertLess(text.index(INTRO), text.index("아직 이 기기는 연결되지 않았어요"))
        # Single status line: unconnected appears once, no other state text.
        self.assertEqual(text.count("아직 이 기기는 연결되지 않았어요"), 1)
        self.assertNotIn("로그인이 만료됐어요", text)
        # 2) Easy term: no '주인 기기' / '주인 승인' / '주인' on the login card.
        self.assertNotIn("주인 기기", text)
        self.assertNotIn("주인 승인", text)
        self.assertNotIn("주인", text)
        self.assertIn("📱 연결 코드 받기", text)
        # 3) Limited auto-login condition + approval place guidance (#970).
        self.assertIn(TAILNET, text)
        self.assertIn(APPROVE, text)
        self.assertNotIn("사설망(Tailscale) 안에서는 자동으로 로그인", text)
        self.assertNotIn("VPN", text)
        # 4) Separate next steps for first installer / code participant.
        self.assertIn(FIRST_INSTALLER, text)
        self.assertIn(PARTICIPANT, text)
        self.assertLess(text.index("📱 연결 코드 받기"), text.index(FIRST_INSTALLER))
        self.assertLess(text.index(FIRST_INSTALLER), text.index(PARTICIPANT))
        # Card fits the viewport horizontally.
        widths = page.evaluate(
            "() => ({doc: document.documentElement.scrollWidth,"
            " vw: window.innerWidth,"
            " card: Math.round(document.querySelector('#login-overlay .login-card')"
            "   .getBoundingClientRect().width)})")
        self.assertLessEqual(widths["doc"], widths["vw"] + 1, widths)
        self.assertLessEqual(widths["card"], widths["vw"], widths)
        shot("01-login-card")

        # 5) Primary button issues a code; the existing 3-step list stays and
        #    the next-step guidance is still visible below.
        page.click("#login-overlay button:has-text('📱 연결 코드 받기')")
        page.wait_for_selector("#pairbox .login-steps", timeout=10000)
        page.wait_for_function(
            "() => /\\d{6}/.test(document.querySelector('#pairbox').innerText)",
            timeout=10000)
        pair_text = _norm(page.inner_text("#pairbox"))
        self.assertRegex(pair_text, r"\b\d{6}\b")
        self.assertIn("승인되면 자동으로 로그인돼요", pair_text)
        self.assertIn("로그인된 기기가 없으면", pair_text)
        self.assertIn("서버 터미널", pair_text)
        self.assertIn("사설망(Tailscale) 주소로 연 대시보드의 같은 승인 카드", pair_text)
        self.assertIn("자동 로그인이 설정된 환경에서만 승인 화면이 열려요", pair_text)
        text_after = card_text()
        self.assertIn(FIRST_INSTALLER, text_after)
        self.assertIn(PARTICIPANT, text_after)
        self.assertNotIn("주인 기기", text_after)
        self.assertEqual(text_after.count("아직 이 기기는 연결되지 않았어요"), 1)
        widths2 = page.evaluate(
            "() => ({doc: document.documentElement.scrollWidth,"
            " vw: window.innerWidth})")
        self.assertLessEqual(widths2["doc"], widths2["vw"] + 1, widths2)
        shot("02-code-issued")

        self.assertEqual(errors, [], f"page errors: {errors}")
        csp = page.evaluate("() => window.__csp || []")
        self.assertEqual(csp, [], f"csp violations: {csp}")

        # Sanity: the isolated test gateway is not the production server and
        # the login card never stores or renders the owner token.
        body_html = page.content()
        self.assertNotIn(TOKEN, body_html)
        status, _ = self._api("/health")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
