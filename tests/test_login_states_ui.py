"""Browser regression for #970: 7 login states x 2 widths show ONE status line.

Optional: runs only where the Python playwright package and a Chromium build
are available, otherwise it is skipped.

  PLAYWRIGHT_BROWSERS_PATH=... LD_LIBRARY_PATH=... \\
    GW_TEST_SHOTS=/path python3 -m unittest tests.test_login_states_ui

Starts an isolated gateway (temporary DB, test tokens) and drives the real
dashboard.html in Chromium at desktop (1280x850) and phone (390x850) through:

  1. unconnected (default)
  2. rejected code       -> top status becomes rejected, code box cleared
  3. code expired (60m)  -> top status becomes code_expired, retry works
  4. status check failed -> unknown + retry button
  5. session expired     -> expired (not unconnected), stable across refresh
  6. logged out          -> loggedout
  7. retry recovery      -> unknown -> 401 confirmed -> unconnected only

Every state must render exactly one current priority status line (no
unconnected text left beside another state), with pageerror 0, CSP 0,
horizontal overflow 0 and no test token in the HTML.
"""
import json
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import gateway

try:
    from playwright.sync_api import sync_playwright
except Exception as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PW_IMPORT_ERROR = str(exc)
else:
    _PW_IMPORT_ERROR = ""

TOKEN = "tok-ui-970-owner"
EXPIRED_TOKEN = "tok-ui-970-expired"
SHOTS = os.environ.get("GW_TEST_SHOTS", "")

UNCONNECTED = ("아직 이 기기는 연결되지 않았어요. 아래에서 연결 코드를 받고 "
               "승인하면 자동으로 로그인돼요.")
EXPIRED = ("로그인이 만료됐어요. 연결 코드를 다시 받아 승인하면 "
           "하던 일을 이어서 할 수 있어요.")
UNKNOWN = ("로그인 상태를 확인하지 못했어요. 인터넷·사설망 연결을 확인하고 "
           "다시 시도해 주세요.")
LOGGEDOUT = "로그아웃했어요. 다시 로그인하면 이어서 쓸 수 있어요."
REJECTED = ("연결이 반려됐어요. 승인하는 분과 코드를 다시 확인하고 "
            "다시 요청해 주세요.")
CODE_EXPIRED = "코드가 만료됐어요(60분). 새 코드를 받아 주세요."
INTRO = "PocketCrew — 내 AI 팀원의 할 일과 결정을 한곳에서 보는 공간이에요."
TAILNET = ("자동 로그인이 설정된 환경에서만 서버의 승인 화면을 이용할 수 있어요. "
           "그 화면이 열리지 않으면 서버 관리자에게 승인 가능한 기기/접속 경로를 확인해 주세요.")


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


class LoginStateUiTest(unittest.TestCase):
    def setUp(self):
        ok, why = _playwright_status()
        if not ok:
            self.skipTest(why)
        temp = tempfile.TemporaryDirectory(prefix="gw-login970-ui-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.data_dir = base / "data"
        self.data_dir.mkdir()
        self.tokens_path = self.data_dir / "tokens.json"
        self.tokens_path.write_text(json.dumps({
            "owner": TOKEN, "pickle": "tok-ui-970-pickle"}))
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

    def test_desktop_seven_states(self):
        self._run_all({"width": 1280, "height": 850}, "desktop")

    def test_phone_seven_states(self):
        self._run_all({"width": 390, "height": 850}, "phone")

    # -- helpers ------------------------------------------------------------
    def _new_page(self, browser, viewport, init_script=""):
        ctx = browser.new_context(viewport=viewport)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("dialog", lambda d: d.accept())
        ctx.add_init_script(
            "try{localStorage.removeItem('gw_token');"
            "localStorage.removeItem('gw_had_session');}catch(e){}"
            "window.__csp=[];document.addEventListener('securitypolicyviolation',"
            " e => window.__csp.push(e.violatedDirective||'csp'));"
            + init_script)
        return ctx, page, errors

    def _wait_overlay(self, page):
        page.goto(self.url + "/", wait_until="load", timeout=45000)
        page.wait_for_selector("#login-overlay .login-card", timeout=15000)
        page.wait_for_function(
            "() => document.querySelector('#login-overlay .login-card')"
            ".innerText.includes('PocketCrew')", timeout=10000)

    def _wait_state(self, page, state, timeout=15000):
        page.wait_for_function(
            "s => { const e=document.querySelector('#auth-status');"
            " return e && e.dataset.authState === s; }",
            arg=state, timeout=timeout)

    def _status_text(self, page):
        return _norm(page.inner_text("#auth-status"))

    def _card_text(self, page):
        return _norm(page.inner_text("#login-overlay .login-card"))

    def _check_hygiene(self, page, errors, ctx, shot_name, shots):
        self.assertEqual(errors, [], f"page errors: {errors}")
        csp = page.evaluate("() => window.__csp || []")
        self.assertEqual(csp, [], f"csp violations: {csp}")
        doc_w, vw = page.evaluate(
            "() => [document.documentElement.scrollWidth, window.innerWidth]")
        self.assertLessEqual(doc_w, vw + 1, (doc_w, vw, shot_name))
        html = page.content()
        self.assertNotIn(TOKEN, html)
        self.assertNotIn(EXPIRED_TOKEN, html)
        if SHOTS:
            Path(SHOTS).mkdir(parents=True, exist_ok=True)
            path = Path(SHOTS) / f"{shot_name}.png"
            page.screenshot(path=str(path), full_page=True)
            shots.append(str(path))
        ctx.close()

    def _run_all(self, viewport, prefix):
        shots = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                self._unconnected(browser, viewport, prefix, shots)
                self._rejected(browser, viewport, prefix, shots)
                self._code_expired(browser, viewport, prefix, shots)
                self._unknown(browser, viewport, prefix, shots)
                self._session_expired(browser, viewport, prefix, shots)
                self._logout(browser, viewport, prefix, shots)
                self._recovery(browser, viewport, prefix, shots)
            finally:
                browser.close()
        self.assertTrue(shots or not SHOTS, "screenshots were requested")

    # -- 1. unconnected -----------------------------------------------------
    def _unconnected(self, browser, viewport, prefix, shots):
        ctx, page, errors = self._new_page(browser, viewport)
        self._wait_overlay(page)
        self._wait_state(page, "")
        st = self._status_text(page)
        card = self._card_text(page)
        self.assertEqual(st, UNCONNECTED)
        self.assertEqual(card.count("아직 이 기기는 연결되지 않았어요"), 1)
        for other in (EXPIRED, UNKNOWN, LOGGEDOUT, REJECTED, CODE_EXPIRED):
            self.assertNotIn(other, card)
        self.assertEqual(card.count(INTRO), 1)
        self.assertNotIn("주인", card)
        self.assertIn(TAILNET, card)
        self.assertIn("자동 로그인이 설정된 환경에서만 · 할 일 없음", card)
        self.assertNotIn("사설망(Tailscale) 안에서는 자동으로 로그인", card)
        self._check_hygiene(page, errors, ctx, f"{prefix}-01-unconnected", shots)

    # -- 2. rejected --------------------------------------------------------
    def _rejected(self, browser, viewport, prefix, shots):
        ctx, page, errors = self._new_page(browser, viewport)
        self._wait_overlay(page)
        self._wait_state(page, "")
        page.click("#login-overlay button:has-text('📱 연결 코드 받기')")
        page.wait_for_function(
            "() => /\\d{6}/.test(document.querySelector('#pairbox').innerText)",
            timeout=10000)
        page.route("**/pair/status*", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body='{"status":"rejected"}'))
        self._wait_state(page, "rejected")
        st = self._status_text(page)
        card = self._card_text(page)
        self.assertEqual(st, f"{REJECTED} 다시 요청하기")
        self.assertNotIn("아직 이 기기는 연결되지 않았어요", card)
        self.assertEqual(card.count("연결이 반려됐어요"), 1)
        self.assertEqual(_norm(page.inner_text("#pairbox")), "")
        # A refresh must keep the single current state.
        page.evaluate("() => refresh()")
        page.wait_for_timeout(300)
        self.assertEqual(self._status_text(page), f"{REJECTED} 다시 요청하기")
        self.assertNotIn("아직 이 기기는 연결되지 않았어요", self._card_text(page))
        self._check_hygiene(page, errors, ctx, f"{prefix}-02-rejected", shots)

    # -- 3. code expired ----------------------------------------------------
    def _code_expired(self, browser, viewport, prefix, shots):
        ctx, page, errors = self._new_page(browser, viewport)
        calls = {"n": 0}

        def start_handler(route):
            calls["n"] += 1
            if calls["n"] == 1:
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"pair_id": "p-exp",
                                               "code": "654321",
                                               "expires_in": 1}))
            else:
                route.continue_()

        page.route("**/pair/start", start_handler)
        self._wait_overlay(page)
        self._wait_state(page, "")
        page.click("#login-overlay button:has-text('📱 연결 코드 받기')")
        self._wait_state(page, "code_expired", timeout=15000)
        st = self._status_text(page)
        card = self._card_text(page)
        self.assertEqual(st, f"{CODE_EXPIRED} 새 코드 받기")
        self.assertNotIn("아직 이 기기는 연결되지 않았어요", card)
        self.assertEqual(card.count("코드가 만료됐어요"), 1)
        self.assertEqual(_norm(page.inner_text("#pairbox")), "")
        if SHOTS:
            Path(SHOTS).mkdir(parents=True, exist_ok=True)
            path = Path(SHOTS) / f"{prefix}-03-code-expired.png"
            page.screenshot(path=str(path), full_page=True)
            shots.append(str(path))
        # Retrying from the expired state returns to the single code flow.
        page.click("#auth-status button:has-text('새 코드 받기')")
        self._wait_state(page, "")
        page.wait_for_function(
            "() => /\\d{6}/.test(document.querySelector('#pairbox').innerText)",
            timeout=10000)
        self.assertEqual(self._status_text(page), UNCONNECTED)
        self.assertEqual(self._card_text(page).count("아직 이 기기는 연결되지 않았어요"), 1)
        self._check_after_shot(page, errors, ctx)

    def _check_after_shot(self, page, errors, ctx):
        self.assertEqual(errors, [], f"page errors: {errors}")
        csp = page.evaluate("() => window.__csp || []")
        self.assertEqual(csp, [], f"csp violations: {csp}")
        doc_w, vw = page.evaluate(
            "() => [document.documentElement.scrollWidth, window.innerWidth]")
        self.assertLessEqual(doc_w, vw + 1, (doc_w, vw))
        html = page.content()
        self.assertNotIn(TOKEN, html)
        self.assertNotIn(EXPIRED_TOKEN, html)
        ctx.close()

    # -- 4. status check failed (unknown) ----------------------------------
    def _unknown(self, browser, viewport, prefix, shots):
        ctx, page, errors = self._new_page(browser, viewport)
        page.route("**/whoami", lambda route: route.abort())
        self._wait_overlay(page)
        self._wait_state(page, "unknown")
        st = self._status_text(page)
        card = self._card_text(page)
        self.assertEqual(st, f"{UNKNOWN} 다시 시도")
        self.assertNotIn("아직 이 기기는 연결되지 않았어요", card)
        self.assertNotIn(EXPIRED, card)
        self._check_hygiene(page, errors, ctx, f"{prefix}-04-unknown", shots)

    # -- 5. session expired -------------------------------------------------
    def _session_expired(self, browser, viewport, prefix, shots):
        init = (f"try{{localStorage.setItem('gw_token','{EXPIRED_TOKEN}');}}"
                "catch(e){}")
        ctx, page, errors = self._new_page(browser, viewport, init)
        page.route("**/whoami", lambda route: route.fulfill(
            status=401, content_type="application/json",
            body='{"error":"unauthorized"}'))
        self._wait_overlay(page)
        self._wait_state(page, "expired")
        st = self._status_text(page)
        card = self._card_text(page)
        self.assertEqual(st, EXPIRED)
        self.assertNotIn("아직 이 기기는 연결되지 않았어요", card)
        self.assertEqual(card.count("로그인이 만료됐어요"), 1)
        # Stays expired across another refresh (not overwritten as unconnected).
        page.evaluate("() => refresh()")
        page.wait_for_timeout(300)
        self.assertEqual(self._status_text(page), EXPIRED)
        self.assertNotIn("아직 이 기기는 연결되지 않았어요", self._card_text(page))
        self._check_hygiene(page, errors, ctx, f"{prefix}-05-session-expired", shots)

        # Cookie-session browser (no stored token) that lost its session also
        # resolves to the single expired state.
        init2 = "try{localStorage.setItem('gw_had_session','1');}catch(e){}"
        ctx2, page2, errors2 = self._new_page(browser, viewport, init2)
        page2.route("**/whoami", lambda route: route.fulfill(
            status=401, content_type="application/json",
            body='{"error":"unauthorized"}'))
        self._wait_overlay(page2)
        self._wait_state(page2, "expired")
        self.assertEqual(self._status_text(page2), EXPIRED)
        self.assertNotIn("아직 이 기기는 연결되지 않았어요", self._card_text(page2))
        self._check_after_shot(page2, errors2, ctx2)

    # -- 6. logged out ------------------------------------------------------
    def _logout(self, browser, viewport, prefix, shots):
        ctx, page, errors = self._new_page(browser, viewport)
        self._wait_overlay(page)
        self._wait_state(page, "")
        page.evaluate("() => logout()")
        self._wait_state(page, "loggedout")
        st = self._status_text(page)
        card = self._card_text(page)
        self.assertEqual(st, LOGGEDOUT)
        self.assertNotIn("아직 이 기기는 연결되지 않았어요", card)
        self._check_hygiene(page, errors, ctx, f"{prefix}-06-loggedout", shots)

    # -- 7. retry recovery: unknown -> confirmed 401 -> unconnected ----------
    def _recovery(self, browser, viewport, prefix, shots):
        ctx, page, errors = self._new_page(browser, viewport)
        page.route("**/whoami", lambda route: route.abort())
        self._wait_overlay(page)
        self._wait_state(page, "unknown")
        self.assertEqual(self._status_text(page), f"{UNKNOWN} 다시 시도")
        # Network recovers and the gateway confirms 401 (unconnected).
        page.unroute("**/whoami")
        page.route("**/whoami", lambda route: route.fulfill(
            status=401, content_type="application/json",
            body='{"error":"unauthorized"}'))
        page.click("#auth-status button:has-text('다시 시도')")
        self._wait_state(page, "")
        st = self._status_text(page)
        card = self._card_text(page)
        self.assertEqual(st, UNCONNECTED)
        self.assertNotIn("로그인 상태를 확인하지 못했어요", card)
        self.assertEqual(card.count("아직 이 기기는 연결되지 않았어요"), 1)
        self._check_hygiene(page, errors, ctx, f"{prefix}-07-recovery", shots)


if __name__ == "__main__":
    unittest.main()
