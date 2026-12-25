"""Browser check of the #896 chat digest card and filtered message search.

Optional: runs only where the Python playwright package and a Chromium build
are available, otherwise it is skipped.

  LD_LIBRARY_PATH=... PLAYWRIGHT_BROWSERS_PATH=... \
    python3 -m unittest tests.test_chat_digest_search_ui

Starts an isolated gateway (temporary DB, test tokens, seeded rooms/messages)
and drives the real dashboard.html in Chromium at desktop (1280x800) and
phone (390x844): open all room -> digest counts -> expand -> jump to an old
message (around window) -> keyword search with highlight/badges -> kind /
sender / room / job / period filters -> empty-result guidance -> click a
result to jump -> job-room digest. Set GW_TEST_SHOTS=/path to keep the
screenshots.
"""
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

import gateway

try:
    from playwright.sync_api import sync_playwright
except Exception as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PW_IMPORT_ERROR = str(exc)
else:
    _PW_IMPORT_ERROR = ""

TOKEN = "tok-ui-896-owner"
SHOTS = os.environ.get("GW_TEST_SHOTS", "")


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


class ChatDigestSearchUiTest(unittest.TestCase):
    def setUp(self):
        ok, why = _playwright_status()
        if not ok:
            self.skipTest(why)
        temp = tempfile.TemporaryDirectory(prefix="gw-chat896-ui-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.data_dir = base / "data"
        self.data_dir.mkdir()
        self.tokens_path = self.data_dir / "tokens.json"
        self.tokens_path.write_text(json.dumps({
            "owner": TOKEN, "pickle": "tok-ui-896-pickle",
            "guava": "tok-ui-896-guava", "coordinator": "tok-ui-896-coord"}))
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
        rooms = getattr(gateway, "chatrooms", None)
        if rooms is not None:
            rooms._ready = False
            rooms.init_schema()
        with gateway.db() as conn:
            ts = gateway.now_iso()
            for aid, name in (("pickle", "Pickle"), ("guava", "Guava"),
                              ("coordinator", "Coordinator")):
                conn.execute(
                    "INSERT OR IGNORE INTO agents(id,name,status,last_seen)"
                    " VALUES(?,?,'idle',?)", (aid, name, ts))
            now = ts
            self.job_id = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "created_at,updated_at,kind) VALUES(?,?,?,?,?,?,?,?)",
                ("owner", "guava", "채팅 검색 UI 일감", "", "running",
                 now, now, "task")).lastrowid
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0),
                                                  QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self._seed()

    # -- HTTP helpers ------------------------------------------------------
    def _api(self, path, method="GET", body=None, token=TOKEN):
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {token}"}
        data = json.dumps(body).encode() if body is not None else None
        req = Request(self.url + path, method=method, data=data,
                      headers=headers)
        try:
            with urlopen(req, timeout=20) as res:
                return res.status, json.loads(res.read() or b"{}")
        except HTTPError as res:
            with res:
                return res.code, json.loads(res.read() or b"{}")

    def _post(self, path, body, token=TOKEN):
        status, data = self._api(path, "POST", body, token)
        self.assertIn(status, (200, 201), f"POST {path} -> {status} {data}")
        return data

    def _room_id(self, kind="all", job_id=None):
        status, data = self._api("/rooms")
        self.assertEqual(status, 200)
        for r in data["rooms"]:
            if r["kind"] == kind and (kind != "job" or r.get("job_id") == job_id):
                return r["id"]
        return None

    def _bulk_room_messages(self, room_id, count, prefix):
        with gateway.db() as conn:
            now = gateway.now_iso()
            conn.executemany(
                "INSERT INTO messages(from_agent,to_agent,job_id,body,"
                "created_at,room_id,mentions) VALUES('owner',NULL,NULL,?,?,?,'[]')",
                [(f"그냥 잡담 {prefix}{i} — 오늘 날씨 좋네", now, room_id)
                 for i in range(count)])

    def _seed(self):
        all_id = self._room_id("all")
        self.assertIsNotNone(all_id)
        self.all_room = all_id
        # 60 older plain messages, then the digest candidates, then 70 newer
        # plain messages so the candidates are outside the latest-50 window.
        self._bulk_room_messages(all_id, 60, "old")
        self.dec_id = self._post(f"/rooms/{all_id}/messages",
                                 {"body": "결정: 배포는 금요일로 확정했습니다."})["id"]
        self.dup_id = self._post(f"/rooms/{all_id}/messages",
                                 {"body": "결정: 배포는 금요일로 확정했습니다."},
                                 token="tok-ui-896-guava")["id"]
        self.todo_id = self._post(f"/rooms/{all_id}/messages",
                                  {"body": "[할 일] @guava 배포 전에 테스트 검토 부탁해요"})["id"]
        self.blk_id = self._post(f"/rooms/{all_id}/messages",
                                 {"body": "⛔ 배포 권한이 없어서 403 에러로 막혔어요"},
                                 token="tok-ui-896-pickle")["id"]
        self.xss_id = self._post(
            f"/rooms/{all_id}/messages",
            {"body": "<script>window.__xss=1</script> 결정: "
                     "<img src=x onerror=window.__xss=2> 배포 주입 테스트"})["id"]
        self._bulk_room_messages(all_id, 70, "new")

        job_room = self._post("/rooms", {"kind": "job", "job_id": self.job_id})["room"]["id"]
        self.job_room = job_room
        self.job_msg_id = self._post(
            f"/rooms/{job_room}/messages",
            {"body": "결정: 일감방 배포 일정 확정"}, token="tok-ui-896-guava")["id"]
        self.dm_id = self._post("/collab/messages", {
            "to_agent": "guava", "body": "1:1 메시지: 배포 확인 부탁드립니다"})["id"]

    # -- browser flow ------------------------------------------------------
    def test_desktop_digest_and_search_flow(self):
        self._run_flow({"width": 1280, "height": 800}, "desktop")

    def test_phone_digest_and_search_flow(self):
        self._run_flow({"width": 390, "height": 844}, "phone")

    def _run_flow(self, viewport, prefix):
        shots = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                self._drive(browser, viewport, prefix, shots)
            finally:
                browser.close()
        time.sleep(1.5)   # let the shortened room long-poll threads finish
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
            "try{localStorage.setItem('gw_token', " + json.dumps(TOKEN) + ");}"
            "catch(e){}"
            "document.addEventListener('securitypolicyviolation', e => {"
            " (window.__csp = window.__csp || []).push(e.violatedDirective || 'csp'); });")
        # Shorten the 20s room long-poll so test teardown leaves no threads waiting.
        ctx.route("**/rooms/*/messages*", lambda route: route.continue_(
            url=route.request.url.replace("wait=20", "wait=1")
            if "wait=20" in route.request.url else route.request.url))
        page.goto(self.url + "/", wait_until="load", timeout=45000)
        page.wait_for_function(
            "() => document.getElementById('view-title') &&"
            " document.getElementById('view-title').textContent.includes('결정')",
            timeout=15000)

        def wait(js, arg=None, timeout=10000):
            page.wait_for_function(js, arg=arg, timeout=timeout)

        def no_overflow(step):
            res = page.evaluate(
                "() => ({doc: document.documentElement.scrollWidth,"
                " vw: window.innerWidth,"
                " bad: [...document.querySelectorAll('.chat-search, .chat-search-row,"
                " .chat-search-results, .chat-cols, .chat-main, .chat-side,"
                " .chat-digest, #chat-msgs, .chat-msg')]"
                ".filter(e => e.offsetParent !== null)"
                ".map(e => Math.round(e.getBoundingClientRect().right))"
                ".filter(r => r > window.innerWidth + 1)})")
            self.assertLessEqual(res["doc"], res["vw"] + 1,
                                 f"{prefix} {step}: page scrolls horizontally ({res})")
            self.assertEqual(res["bad"], [],
                             f"{prefix} {step}: elements overflow viewport ({res})")

        # 1. go to chat view and open the all room
        page.click('.nav[data-view="chat"]')
        wait("() => !document.getElementById('view-chat').classList.contains('hidden')"
             " && document.querySelectorAll('#chat-room-list .chat-room').length > 0")
        page.click("#chat-room-list .chat-room >> nth=0")
        wait("() => document.querySelectorAll('#chat-msgs .chat-msg').length > 0 &&"
             " (function(){ const s=document.getElementById('chat-digest-summary');"
             " return s && /결정 \\d+/.test(s.textContent); })()")
        summary = page.inner_text("#chat-digest-summary")
        self.assertIn("결정 2", summary, summary)
        self.assertIn("할 일 1", summary, summary)
        self.assertIn("막힘 1", summary, summary)
        # collapsed by default
        self.assertFalse(page.evaluate(
            "() => document.getElementById('chat-digest').hasAttribute('open')"))
        # the first digest item (old decision) is outside the latest-50 window
        self.assertIsNone(page.query_selector(f"#chat-m-{self.dec_id}"))
        no_overflow("01-room")
        shot("01-room-digest-collapsed")

        # 2. expand digest: 3 sections, dedupe shown
        page.click("#chat-digest-summary")
        wait("() => document.getElementById('chat-digest').hasAttribute('open')")
        sec = page.evaluate(
            "() => [...document.querySelectorAll('#chat-digest .chat-digest-sec')]"
            ".map(s => ({kind: s.dataset.kind, count: s.querySelectorAll('.chat-digest-item').length,"
            " text: s.textContent}))")
        self.assertEqual([s["kind"] for s in sec],
                         ["decision", "todo", "blocker"])
        self.assertEqual([s["count"] for s in sec], [2, 1, 1])
        dec_html = page.inner_html('#chat-digest .chat-digest-sec[data-kind="decision"]')
        self.assertIn("+중복 1", dec_html)
        self.assertIn("배포는 금요일로 확정", dec_html)
        self.assertIn("검토 부탁", page.inner_text('#chat-digest [data-kind="todo"]'))
        self.assertIn("권한이 없어서", page.inner_text('#chat-digest [data-kind="blocker"]'))
        no_overflow("02-digest-open")
        shot("02-digest-expanded")

        # 3. jump to the old decision message via digest link (around window)
        page.click(f'#chat-digest .chat-digest-item[data-mid="{self.dec_id}"] .chat-jump')
        wait("(mid) => !!document.getElementById('chat-m-' + mid)", arg=self.dec_id)
        el = page.inner_text(f"#chat-m-{self.dec_id}")
        self.assertIn("배포는 금요일로 확정", el)
        self.assertIn(f"chat-m-{self.dec_id}", page.evaluate(
            "() => [...document.querySelectorAll('#chat-msgs .chat-msg')]"
            ".map(e => e.id)"))
        no_overflow("03-jump")
        shot("03-digest-jump-old-message")

        # 4. keyword search: 7 results across all room, job room, 1:1
        page.fill("#chat-q", "배포")
        page.click("#chat-search-go")
        wait("() => document.querySelectorAll('#chat-search-results .chat-sr-item').length === 7")
        head = page.inner_text("#chat-search-results .chat-sr-head")
        self.assertIn("결과 7건", head)
        self.assertIn("결정 4", head)
        self.assertIn("할 일 2", head)
        self.assertIn("막힘 1", head)
        items = page.evaluate(
            "() => [...document.querySelectorAll('#chat-search-results .chat-sr-item')]"
            ".map(e => ({mid: e.dataset.mid, meta: e.querySelector('.chat-sr-meta').textContent,"
            " html: e.querySelector('.chat-sr-text').innerHTML,"
            " text: e.querySelector('.chat-sr-text').textContent}))")
        self.assertEqual(len(items), 7)
        self.assertTrue(all("<mark>" in it["html"] for it in items),
                        [it["html"][:80] for it in items])
        self.assertTrue(all("배포" in it["text"] for it in items))
        # room / job badges present
        metas = " | ".join(it["meta"] for it in items)
        self.assertIn(f"#{self.job_id}", metas)
        self.assertIn("1:1", metas)
        self.assertIn("전체", metas)
        self.assertIn("일감방", metas)
        # XSS: payload rendered as text, no script/img injected
        xss_item = [it for it in items if it["mid"] == str(self.xss_id)][0]
        self.assertIn("xss=1</script>", xss_item["text"])
        self.assertIn("&lt;/script&gt;", xss_item["html"])
        self.assertNotIn("<script", xss_item["html"])
        self.assertNotIn("<img", xss_item["html"])
        self.assertEqual(page.evaluate(
            "() => document.querySelectorAll('#chat-search-results script,"
            " #chat-search-results img').length"), 0)
        self.assertIsNone(page.evaluate("() => window.__xss"))
        self.assertIsNone(page.evaluate("() => window.__csp || null"))
        no_overflow("04-search")
        shot("04-search-results")

        # 5. kind filter: blocker only
        page.select_option("#chat-kind", "blocker")
        page.click("#chat-search-go")
        wait("() => document.querySelectorAll('#chat-search-results .chat-sr-item').length === 1")
        only = page.inner_text("#chat-search-results .chat-sr-item")
        self.assertIn("막혔어요", only)
        self.assertIn("막힘", page.inner_text("#chat-search-results .chat-sr-meta"))
        shot("05-search-kind-blocker")

        # 6. sender filter (guava), kind back to all
        page.select_option("#chat-kind", "all")
        page.select_option("#chat-from", "guava")
        page.click("#chat-search-go")
        wait("() => { const items=document.querySelectorAll('#chat-search-results .chat-sr-item');"
             " return items.length === 2 && [...items].every(e => /Guava/.test(e.textContent)); }")
        shot("06-search-from-guava")

        # 7. job filter (number input)
        page.select_option("#chat-from", "")
        page.fill("#chat-job-filter", str(self.job_id))
        page.click("#chat-search-go")
        wait("() => { const items=document.querySelectorAll('#chat-search-results .chat-sr-item');"
             " return items.length === 1 && items[0].dataset.mid === '" + str(self.job_msg_id) + "'; }")
        meta = page.inner_text("#chat-search-results .chat-sr-item .chat-sr-meta")
        self.assertIn(f"#{self.job_id}", meta)
        self.assertIn("일감방", meta)

        # 8. room filter (job room select) — same single hit
        page.fill("#chat-job-filter", "")
        page.select_option("#chat-room-filter", str(self.job_room))
        page.click("#chat-search-go")
        wait("() => document.querySelectorAll('#chat-search-results .chat-sr-item').length === 1")
        self.assertEqual(page.get_attribute(
            "#chat-search-results .chat-sr-item", "data-mid"), str(self.job_msg_id))
        page.select_option("#chat-room-filter", "")

        # 9. period filter far in the future -> empty-result guidance
        page.fill("#chat-since", "2027-01-01")
        page.fill("#chat-until", "2027-01-02")
        page.click("#chat-search-go")
        wait("() => { const e=document.querySelector('#chat-search-results .chat-sr-empty');"
             " return e && /검색 결과가 없어요/.test(e.textContent); }")
        empty = page.inner_text("#chat-search-results .chat-sr-empty")
        self.assertIn("검색 결과가 없어요", empty)
        self.assertIn("기간을 넓히거나", empty)
        self.assertEqual(page.locator(
            "#chat-search-results .chat-sr-empty button").count(), 2)
        no_overflow("09-empty")
        shot("09-search-empty")

        # 10. "기간 지우고 다시 검색" restores the 7 results
        page.click('#chat-search-results button:has-text("기간 지우고 다시 검색")')
        wait("() => document.querySelectorAll('#chat-search-results .chat-sr-item').length === 7")
        self.assertEqual(page.input_value("#chat-since"), "")
        self.assertEqual(page.input_value("#chat-until"), "")

        # 11. click the job-room result -> switches room, flashes the message
        page.click(f'#chat-search-results .chat-sr-item[data-mid="{self.job_msg_id}"]')
        wait("(mid) => !!document.getElementById('chat-m-' + mid)", arg=self.job_msg_id)
        self.assertIn("일감방 배포 일정", page.inner_text(f"#chat-m-{self.job_msg_id}"))
        wait("() => /결정 1 · 할 일 0 · 막힘 0/.test(document.getElementById('chat-digest-summary').textContent)")
        no_overflow("11-job-room-jump")
        shot("11-jump-job-room")

        # 12. clear search hides results panel
        page.click('#chat-search button:has-text("초기화")')
        wait("() => document.getElementById('chat-search-results').classList.contains('hidden')")
        self.assertEqual(page.input_value("#chat-q"), "")

        # 13. global top search: message hit with a room jumps into chat
        if prefix == "desktop":
            page.fill("#search", "주입")
            page.wait_for_function(
                "() => [...document.querySelectorAll('#gsearch-panel .gs-item')]"
                ".some(e => e.textContent.includes('전체방') && e.textContent.includes('주입'))",
                timeout=10000)
            gs_item = page.evaluate(
                "() => [...document.querySelectorAll('#gsearch-panel .gs-item')]"
                ".find(e => e.textContent.includes('전체방') && e.textContent.includes('주입'))"
                ".textContent")
            self.assertIn("결정", gs_item)
            page.click("#gsearch-panel .gs-item:has-text('주입')")
            wait("(mid) => !!document.getElementById('chat-m-' + mid)", arg=self.xss_id)
            self.assertIn("주입 테스트", page.inner_text(f"#chat-m-{self.xss_id}"))
            wait("() => /결정 2 · 할 일 1 · 막힘 1/.test("
                 "document.getElementById('chat-digest-summary').textContent)")
            shot("13-global-search-jump")

        self.assertEqual(errors, [], f"page errors: {errors}")


if __name__ == "__main__":
    unittest.main()
