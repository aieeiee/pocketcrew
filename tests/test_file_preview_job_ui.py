"""Job-context file preview (#813).

The job detail drawer (``drawerBlock``) and the goal/ job cards
(``updatesSection``) used to render only a download + SHA-256 button for a
file output, so a file attached to a job could not be previewed from the
job — while the inbox decision card (``attachmentsHtml``) already had a
"👁️ 바로보기" button.  These tests pin the wiring.

The static wiring checks always run.  The browser check runs only where the
Python ``playwright`` package with a Chromium build is available, otherwise
it is skipped::

    python -m unittest tests.test_file_preview_job_ui
"""
import importlib.util
import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.parse
import zlib
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import gateway

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "dashboard.html").read_text(encoding="utf-8")
TOKEN = "test-owner-token-not-real"


class QuietHandler(gateway.Handler):
    def log_message(self, *_args):
        pass


def func_text(html, name):
    start = html.index("function " + name + "(")
    end = html.find("\nfunction ", start + 1)
    return html[start:end if end > 0 else len(html)]


class FilePreviewJobWiringTest(unittest.TestCase):
    """The preview button is wired into every job-context file row."""

    def test_preview_helper_uses_same_rule_as_attachments(self):
        can = func_text(HTML, "canPreviewName")
        for ext in (".md", ".txt", ".json", ".csv", ".srt"):
            self.assertIn(f'"{ext}"', can)
        self.assertIn("fileKindOf(name)", can)
        self.assertIn('["image","video","audio"]', can)

    def test_preview_button_opens_shared_modal(self):
        btn = func_text(HTML, "filePreviewBtn")
        self.assertIn("canPreviewName(fileName)", btn)
        self.assertIn('data-pv-uid="${uid}"', btn)
        self.assertIn("previewFile(${uid})", btn)
        self.assertIn("👁️ 바로보기", btn)
        self.assertIn('return ""', btn)

    def test_drawer_block_has_preview_button(self):
        drawer = func_text(HTML, "drawerBlock")
        self.assertIn("filePreviewBtn(u.id,u.file_name)", drawer)
        # existing download / sha actions stay
        self.assertIn("downloadFile(${u.id}", drawer)
        self.assertIn("showFileSha(${u.id})", drawer)

    def test_updates_section_has_preview_button(self):
        updates = func_text(HTML, "updatesSection")
        self.assertIn("filePreviewBtn(u.id,u.file_name)", updates)
        self.assertIn("downloadFile(${u.id}", updates)

    def test_inbox_decision_file_and_bn_feed_have_preview_button(self):
        inbox = func_text(HTML, "inboxItem")
        self.assertIn("filePreviewBtn(u.id,u.file_name)", inbox)
        bn = func_text(HTML, "bnFeedHtml")
        self.assertIn("filePreviewBtn(f.update_id,f.file_name)", bn)

    def test_preview_modal_resolves_files_outside_recent_500(self):
        info = func_text(HTML, "previewFileInfo")
        self.assertIn("state.files", info)
        self.assertIn("findUpdateById(uid)", info)
        self.assertIn("kind:fileKindOf(u.file_name)", info)
        self.assertIn("ext:fileExtOf(u.file_name)", info)
        modal = func_text(HTML, "openPreviewModal")
        self.assertIn("const f=previewFileInfo(uid);if(!f)return;", modal)

    def test_attachments_html_keeps_its_own_preview(self):
        # #749/#760 owns attachmentsHtml(); the #813 fix must not remove
        # its inline preview wiring.
        self.assertIn("previewFile(${x.id},'${rowSlot}')", HTML)
        self.assertIn("function descendantJobs(j)", HTML)


def _playwright_available():
    if importlib.util.find_spec("playwright") is None:
        return False, "python playwright not installed"
    return True, ""


class FilePreviewJobUiTest(unittest.TestCase):
    """Browser check: preview works from the job drawer and goal detail."""

    def setUp(self):
        ok, why = _playwright_available()
        if not ok:
            self.skipTest(why)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        patches = (
            patch.object(gateway, "DB_PATH", self.base / "test.db"),
            patch.object(gateway, "TOKENS_PATH", self.base / "tokens.json"),
            patch.object(gateway, "DEMO", False),
            patch.dict(os.environ, {"GW_OWNER_CIDRS": "",
                                    "GW_NOTIFY_CMD": "",
                                    "GW_NOTIFY_WEBHOOK": "",
                                    "GW_AUTOMATION": "0"}),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        old_data_dir = getattr(gateway, "_data_dir", None)
        patches2 = (
            patch.object(gateway, "BASE", ROOT),
        )
        for p in patches2:
            p.start()
            self.addCleanup(p.stop)
        (self.base / "tokens.json").write_text(json.dumps({"owner": TOKEN}))
        gateway.init_db()
        rooms = getattr(gateway, "chatrooms", None)
        if rooms is not None:
            rooms._ready = False
            rooms.init_schema()
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.agent_token = self.call(
            "/agents", {"id": "pickle", "name": "블루베리",
                        "role": "test", "parent_id": "owner"})["token"]
        self.story, self.goal = self.seed()

    def call(self, path, data=None, token=TOKEN, raw=None):
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {token}"}
        body = raw if raw is not None else (
            json.dumps(data).encode() if data is not None else None)
        req = Request(self.url + path, method="POST" if body is not None else "GET",
                      data=body, headers=headers)
        try:
            with urlopen(req, timeout=10) as res:
                return json.loads(res.read() or b"{}")
        except HTTPError as e:
            self.fail(f"{path} -> HTTP {e.code}: {e.read()!r}")

    def seed(self):
        def mk(title, kind, parent=None):
            body = {"to_agent": "pickle", "title": title, "kind": kind,
                    "body": f"{title} 본문", "acceptance": "파일 바로보기 동작 확인"}
            if parent:
                body["parent_id"] = parent
            return self.call("/jobs", body)["job"]["id"]

        goal = mk("파일 바로보기 테스트 목표", "goal")
        epic = mk("파일 바로보기 테스트 에픽", "epic", goal)
        story = mk("[813] 파일 바로보기 재현 일감", "story", epic)

        def chunk(tag, data):
            return (struct.pack(">I", len(data)) + tag + data
                    + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))
        png = (b"\x89PNG\r\n\x1a\n"
               + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
               + chunk(b"IEND", b""))
        files = [("설계서.md", "# 설계서\n\n- 항목 1\n".encode()),
                 ("report.txt", b"hello txt preview\n"),
                 ("shot.png", png),
                 ("bundle.zip", b"PK\x05\x06" + b"\x00" * 18)]
        for name, content in files:
            self.call(f"/jobs/{story}/files?name={urllib.parse.quote(name)}",
                      token=self.agent_token, raw=content)
        self.call(f"/jobs/{story}/updates",
                  {"type": "decision", "title": "설계안 A/B 중 고르기",
                   "body": "선택지 A / B"}, token=self.agent_token)
        return story, goal

    def _modal(self, page):
        return page.evaluate("""() => {
          const m=document.getElementById('pv-modal');
          const body=document.getElementById('pv-modal-body');
          const media=body?body.querySelector('img,video,audio'):null;
          return {display:m?m.style.display:null,
            ttl:(document.getElementById('pv-modal-ttl')||{}).textContent||'',
            text:body?body.innerText:null,
            html:body?body.innerHTML:'',
            media:media?{tag:media.tagName,src:media.getAttribute('src'),
              nw:media.naturalWidth||0}:null};
        }""")

    def test_preview_from_job_drawer_and_goal_detail(self):
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:  # pragma: no cover
            self.skipTest(f"playwright import failed: {e}")
        try:
            pw = sync_playwright().start()
            browser = pw.chromium.launch()
        except Exception as e:  # pragma: no cover
            self.skipTest(f"chromium unavailable: {str(e)[:200]}")
        self.addCleanup(pw.stop)
        self.addCleanup(browser.close)

        for viewport in ({"width": 1280, "height": 900},
                         {"width": 390, "height": 844}):
            ctx = browser.new_context(viewport=viewport)
            ctx.add_init_script(
                "localStorage.setItem('gw_token', %s);" % json.dumps(TOKEN))
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"{self.url}/?job={self.story}", wait_until="load",
                      timeout=30000)
            page.wait_for_selector("#drawer button[data-pv-uid]",
                                   timeout=15000)
            page.wait_for_timeout(800)

            # drawer: 3 previewable files get a button, the zip does not
            self.assertEqual(
                page.locator("#drawer button[data-pv-uid]").count(), 3)
            rows = page.evaluate("""() => [...document.querySelectorAll('#drawer .block')]
              .map(b => b.innerText)""")
            zip_row = next(r for r in rows if "bundle.zip" in r)
            self.assertNotIn("바로보기", zip_row)

            # click each preview button and check the shared modal content
            for uid in ("1", "2", "3"):
                btn = page.locator(
                    f'#drawer button[data-pv-uid="{uid}"]').first
                btn.scroll_into_view_if_needed(timeout=3000)
                btn.click(timeout=4000)
                page.wait_for_function(
                    "document.getElementById('pv-modal') && "
                    "document.getElementById('pv-modal').style.display==='flex'",
                    timeout=8000)
                page.wait_for_timeout(400)
                m = self._modal(page)
                self.assertEqual(m["display"], "flex")
                if uid == "1":
                    self.assertIn("설계서", m["ttl"])
                    self.assertIn("항목 1", m["text"])
                    self.assertIn("<h1>", m["html"])
                elif uid == "2":
                    self.assertIn("hello txt preview", m["text"])
                else:
                    self.assertIn("shot.png", m["ttl"])
                    self.assertEqual(m["media"]["tag"], "IMG")
                    self.assertEqual(m["media"]["src"], "/files/3?inline=1")
                    # wait for image decode
                    page.wait_for_function(
                        "() => {const i=document.querySelector('#pv-modal-body img');"
                        "return i && i.complete && i.naturalWidth>0}",
                        timeout=5000)
                page.evaluate("closePreviewModal(true)")
                page.wait_for_timeout(300)

            # older files outside state.files still preview via job updates
            page.evaluate("closeJob(); state.files=[];")
            page.evaluate("previewFile(1)")
            page.wait_for_function(
                "document.getElementById('pv-modal') && "
                "document.getElementById('pv-modal').style.display==='flex'",
                timeout=8000)
            page.wait_for_timeout(300)
            self.assertIn("설계서", self._modal(page)["text"])
            page.evaluate("closePreviewModal(true)")

            # goal detail (updatesSection) rows also have the preview button
            page.evaluate(f"switchView('issues'); openGoal({self.goal});")
            page.wait_for_function(
                "document.querySelectorAll('#goals button[data-pv-uid]').length>0",
                timeout=8000)
            self.assertEqual(
                page.locator("#goals button[data-pv-uid]").count() >= 3, True)

            # inbox decision card preview still works (regression guard)
            page.evaluate("closeGoal(); switchView('inbox');")
            page.wait_for_timeout(500)
            page.evaluate("""() => {document.querySelectorAll('#inbox [id^="dec-card-"]')
              .forEach(el => {const m=el.id.match(/dec-card-(\\d+)/);
                if(m && !el.classList.contains('open')) toggleDecision(+m[1]);});}""")
            page.wait_for_timeout(500)
            page.evaluate("previewFile(2, 'dec-preview-inbox-4-2')")
            page.wait_for_function(
                "document.getElementById('pv-modal') && "
                "document.getElementById('pv-modal').style.display==='flex'",
                timeout=8000)
            page.wait_for_timeout(300)
            self.assertIn("hello txt preview", self._modal(page)["text"])
            page.evaluate("closePreviewModal(true)")

            self.assertEqual(errors, [])
            ctx.close()


if __name__ == "__main__":
    unittest.main()
