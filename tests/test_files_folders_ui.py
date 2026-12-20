"""Browser check of the file-vault folder UI (#805, design #803 §6.2).

Optional: runs only where the Python playwright package and a Chromium build
are available, otherwise it is skipped.

  python3 -m unittest tests.test_files_folders_ui

Starts an isolated gateway (temporary DB, test tokens, 4 uploaded files) and
drives the real dashboard.html in Chromium at desktop (1280x800) and phone
(390x844): create folder -> duplicate/invalid errors -> folder filter ->
single-file move -> bulk move -> unclassified view -> bulk move back ->
empty folder -> rename -> delete (files return to unclassified) -> existing
download/preview links -> list error state + retry -> 403 friendly message
for another agent. Set GW_TEST_SHOTS=/path to keep the screenshots.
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

TOKEN = "tok-ui-owner"
OTHER_TOKEN = "tok-ui-pickle"
SHOTS = os.environ.get("GW_TEST_SHOTS", "")

SEED_FILES = {
    "보고서.md": "# report\n\nhello folder\n".encode("utf-8"),
    "이미지.png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 24,
    "메모.txt": "메모 내용\n".encode("utf-8"),
    "로그.csv": b"a,b\n1,2\n",
}


class QuietHandler(gateway.Handler):
    def log_message(self, *_args):
        pass


_PW_STATUS = None


def _playwright_status():
    """Import + launch check, cached: skip where playwright/chromium is missing."""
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


class FilesFoldersUiTest(unittest.TestCase):
    def setUp(self):
        ok, why = _playwright_status()
        if not ok:
            self.skipTest(why)
        temp = tempfile.TemporaryDirectory(prefix="gw-folder-ui-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.data_dir = base / "data"
        self.data_dir.mkdir()
        self.db_path = self.data_dir / "gateway.db"
        self.tokens_path = self.data_dir / "tokens.json"
        self.tokens_path.write_text(json.dumps({
            "owner": TOKEN, "pickle": OTHER_TOKEN, "coordinator": "tok-ui-coord"}))
        patches = (
            patch.object(gateway, "DB_PATH", self.db_path),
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
            for aid in ("pickle", "coordinator", "guava"):
                conn.execute(
                    "INSERT OR IGNORE INTO agents(id,name,status,last_seen)"
                    " VALUES(?,?,'idle',?)", (aid, aid.title(), ts))
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0),
                                                  QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self._reset_counters)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self._seed()

    def _reset_counters(self):
        gateway._active_upload_writes = 0
        gateway._active_single_bytes = 0
        gateway.stop_upload_cleanup_thread()
        with gateway._upload_locks_guard:
            gateway._upload_locks.clear()

    # -- HTTP helpers ------------------------------------------------------
    def _raw(self, path, method="GET", body=None, token=TOKEN,
             content_type="application/json"):
        headers = {"User-Agent": "folder-ui-test/1.0"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body).encode()
                headers["Content-Type"] = content_type
            else:
                data = body
                headers["Content-Type"] = content_type
        req = Request(self.url + path, method=method, data=data,
                      headers=headers)
        try:
            with urlopen(req, timeout=20) as res:
                return res.status, res.read()
        except HTTPError as res:
            with res:
                return res.code, res.read()

    def _api(self, path, method="GET", body=None, token=TOKEN):
        code, raw = self._raw(path, method, body, token)
        self.assertLess(code, 400, f"{method} {path} -> {code} {raw[:200]!r}")
        return json.loads(raw or b"{}")

    def _seed(self):
        job = self._api("/jobs", "POST", {
            "to_agent": "coordinator", "kind": "goal",
            "title": "파일함 폴더 UI 실측", "acceptance": "folders work"})["job"]["id"]
        self.job = job
        for name, data in SEED_FILES.items():
            code, raw = self._raw(
                f"/jobs/{job}/files?name={quote(name)}&title={quote(name)}",
                "POST", data, content_type="application/octet-stream")
            self.assertEqual(code, 201, raw)
        files = self._api("/files")["files"]
        self.assertEqual(len(files), len(SEED_FILES))
        self.files_by_name = {f["file_name"]: f for f in files}

    # -- browser flow ------------------------------------------------------
    def test_desktop_folder_flow(self):
        self._run_flow({"width": 1280, "height": 800}, "desktop")

    def test_phone_folder_flow(self):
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
        errors, dialogs, requests = [], [], []

        def shot(name):
            if SHOTS:
                Path(SHOTS).mkdir(parents=True, exist_ok=True)
                path = Path(SHOTS) / f"{prefix}-{name}.png"
                page.screenshot(path=str(path), full_page=True)
                shots.append(str(path))

        answers = {"prompt": [], "confirm": []}

        def on_dialog(d):
            dialogs.append((d.type, d.message))
            if d.type == "prompt":
                val = answers["prompt"].pop(0) if answers["prompt"] else None
                d.dismiss() if val is None else d.accept(val)
            elif d.type == "confirm":
                ok = answers["confirm"].pop(0) if answers["confirm"] else True
                d.accept() if ok else d.dismiss()
            else:
                d.accept()

        page.on("dialog", on_dialog)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", lambda r: requests.append(r.url))
        ctx.add_init_script(
            "try{localStorage.setItem('gw_token', " + json.dumps(TOKEN) + ");}"
            "catch(e){}"
            "document.addEventListener('securitypolicyviolation', e => {"
            " (window.__csp = window.__csp || []).push(e.violatedDirective || 'csp'); });")
        page.goto(self.url + "/", wait_until="load", timeout=45000)
        page.wait_for_function(
            "() => { const el=document.getElementById('folder-summary');"
            " return el && /폴더 \\d+개/.test(el.textContent); }", timeout=15000)

        def wait(js, arg=None, timeout=8000):
            page.wait_for_function(js, arg=arg, timeout=timeout)

        def msg():
            return page.evaluate(
                "() => { const e=document.getElementById('folder-msg');"
                " return {cls:e.className, text:e.textContent.trim()}; }")

        def chips():
            return page.evaluate(
                "() => [...document.querySelectorAll('#folder-chips .folder-chip')]"
                ".map(c => { const p=c.querySelector('.folder-pick'); return {"
                " folder:p.dataset.folder, id:c.dataset.folderId||null,"
                " name:(p.querySelector('.fname')||{}).textContent||'',"
                " cnt:(p.querySelector('.cnt')||{}).textContent||'',"
                " active:c.classList.contains('active')}; })")

        def card_count():
            return page.locator("#files .file-card").count()

        def uid_of(name):
            uid = page.evaluate(
                "(name) => { const c=[...document.querySelectorAll('#files .file-card')]"
                ".find(x => x.querySelector('.ttl').textContent.includes(name));"
                " return c ? parseInt(c.id.replace('file-card-',''),10) : null; }", name)
            self.assertIsNotNone(uid, f"file card for {name} not shown")
            return uid

        def no_overflow(step):
            res = page.evaluate(
                "() => ({doc: document.documentElement.scrollWidth,"
                " vw: window.innerWidth,"
                " bad: [...document.querySelectorAll('#folder-chips .folder-chip,"
                " #folderbar, #file-selbar, #files .file-card, #files select')]"
                ".filter(e => e.offsetParent !== null)"
                ".map(e => e.getBoundingClientRect().right)"
                ".filter(r => r > window.innerWidth + 1)})")
            self.assertLessEqual(res["doc"], res["vw"] + 1,
                                 f"{prefix} {step}: page scrolls horizontally")
            self.assertEqual(res["bad"], [],
                             f"{prefix} {step}: elements overflow the viewport")

        page.click('.nav[data-view="files"]')
        wait("() => !document.getElementById('view-files').classList.contains('hidden')")

        # 1. initial state: 전체 4 / 미분류 4, no folders yet
        self.assertEqual(card_count(), 4)
        sig = chips()
        self.assertEqual([c["folder"] for c in sig], ["all", "unclassified"])
        self.assertEqual((sig[0]["cnt"], sig[1]["cnt"]), ("4", "4"))
        self.assertTrue(sig[0]["active"])
        self.assertEqual(page.inner_text("#folder-summary"), "폴더 0개 · 파일 4개")
        no_overflow("01-initial")
        shot("01-initial")

        # 2. create a folder through the UI
        page.fill("#new-folder-name", "보고서")
        page.click("#new-folder-btn")
        wait("() => [...document.querySelectorAll('#folder-chips .fname')]"
             ".some(e => e.textContent === '보고서')")
        m = msg()
        self.assertIn("ok", m["cls"])
        self.assertIn("'보고서' 폴더를 만들었어요", m["text"])
        self.assertEqual(page.input_value("#new-folder-name"), "")
        folder_chip = [c for c in chips() if c["name"] == "보고서"]
        self.assertEqual(len(folder_chip), 1)
        self.assertEqual(folder_chip[0]["cnt"], "0")
        no_overflow("02-folder-created")
        shot("02-folder-created")

        # 3. duplicate name -> 409 inline message
        page.fill("#new-folder-name", "보고서")
        page.click("#new-folder-btn")
        wait("() => { const e=document.getElementById('folder-msg');"
             " return e.classList.contains('err') && /이미 있어요/.test(e.textContent); }")
        m = msg()
        self.assertIn("같은 이름의 폴더가 이미 있어요", m["text"])
        self.assertIn("('보고서')", m["text"])
        shot("03-duplicate-error")

        # 4. invalid characters -> 400 message; empty and 61 chars -> message
        page.fill("#new-folder-name", "a/b")
        page.click("#new-folder-btn")
        wait("() => { const e=document.getElementById('folder-msg');"
             " return e.classList.contains('err') && /쓸 수 없어요/.test(e.textContent); }")
        page.fill("#new-folder-name", "   ")
        page.click("#new-folder-btn")
        wait("() => /폴더 이름을 입력해 주세요/.test("
             "document.getElementById('folder-msg').textContent)")
        page.evaluate("() => document.getElementById('new-folder-name')"
                      ".removeAttribute('maxlength')")
        page.fill("#new-folder-name", "가" * 61)
        page.click("#new-folder-btn")
        wait("() => /60자까지/.test(document.getElementById('folder-msg').textContent)")
        page.evaluate("() => document.getElementById('new-folder-name')"
                      ".setAttribute('maxlength','60')")
        self.assertEqual(len(self._api("/folders")["folders"]), 1)

        # 5. second folder
        page.fill("#new-folder-name", "영상")
        page.click("#new-folder-btn")
        wait("() => [...document.querySelectorAll('#folder-chips .fname')]"
             ".some(e => e.textContent === '영상')")
        by_name = {f["name"]: f for f in self._api("/folders")["folders"]}
        rep_id, vid_id = by_name["보고서"]["id"], by_name["영상"]["id"]

        # 6. single-file move: 보고서.md -> 보고서
        uid_report = uid_of("보고서.md")
        page.select_option(f"#file-mv-{uid_report}", value=str(rep_id))
        wait("(id) => { const c=document.querySelector("
             "'#folder-chips [data-folder-id=\"'+id+'\"] .cnt');"
             " return c && c.textContent === '1'; }", arg=rep_id)
        wait("(uid) => { const t=document.querySelector('#file-card-'+uid+' .folder-tag');"
             " return t && t.textContent.includes('보고서'); }", arg=uid_report)
        m = msg()
        self.assertIn("ok", m["cls"])
        self.assertIn("보고서.md", m["text"])
        listed = self._api(f"/files?folder_id={rep_id}")
        self.assertEqual([f["update_id"] for f in listed["files"]], [uid_report])
        self.assertEqual(listed["files"][0]["download"], f"/files/{uid_report}")
        code, data = self._raw(f"/files/{uid_report}")
        self.assertEqual((code, data), (200, SEED_FILES["보고서.md"]))
        self.assertEqual(chips()[-2]["cnt"], "1")
        self.assertEqual(chips()[-1]["cnt"], "0")  # 영상 still empty
        no_overflow("04-file-moved")
        shot("04-file-moved")

        # 7. folder filter uses the server query (?folder_id=)
        before = sum(1 for u in requests if f"folder_id={rep_id}" in u)
        page.click(f"#folder-chips .folder-pick[data-folder='{rep_id}']")
        wait("() => document.querySelectorAll('#files .file-card').length === 1")
        self.assertIn("폴더 '보고서'", page.inner_text("#file-count"))
        self.assertEqual(uid_of("보고서.md"), uid_report)
        self.assertEqual(
            page.get_attribute(
                f"#folder-chips .folder-chip[data-folder-id='{rep_id}'] .folder-pick",
                "aria-pressed"), "true")
        self.assertTrue(
            any(f"folder_id={rep_id}" in u for u in requests[before:]),
            "folder selection did not query GET /files?folder_id=")
        no_overflow("05-folder-filter")
        shot("05-folder-filter")

        # 8. the 5s refresh must not wipe the folder selection or the list
        page.wait_for_timeout(6300)
        after = sum(1 for u in requests if f"folder_id={rep_id}" in u)
        self.assertGreater(after, before, "5s refresh did not re-query the folder")
        self.assertEqual(card_count(), 1)
        self.assertIn("폴더 '보고서'", page.inner_text("#file-count"))
        self.assertTrue(chips()[2]["active"])
        self.assertEqual(chips()[2]["name"], "보고서")

        # 9. bulk move two files: 전체 -> select -> 영상
        page.click("#folder-chips .folder-pick[data-folder='all']")
        wait("() => document.querySelectorAll('#files .file-card').length === 4")
        uid_memo, uid_log = uid_of("메모.txt"), uid_of("로그.csv")
        page.check(f"#file-check-{uid_memo}")
        page.check(f"#file-check-{uid_log}")
        wait("() => { const b=document.getElementById('file-selbar');"
             " return !b.classList.contains('hidden') && /2개 선택/.test(b.textContent); }")
        no_overflow("06-selected")
        shot("06-selected")
        page.select_option("#bulk-folder-target", value=str(vid_id))
        page.click("#bulk-move-btn")
        wait("() => /2개 파일을 '영상' 폴더로 옮겼어요/.test("
             "document.getElementById('folder-msg').textContent)")
        wait("(id) => { const c=document.querySelector("
             "'#folder-chips [data-folder-id=\"'+id+'\"] .cnt');"
             " return c && c.textContent === '2'; }", arg=vid_id)
        self.assertTrue(page.is_hidden("#file-selbar"))
        self.assertEqual(chips()[0]["cnt"], "4")
        self.assertEqual(chips()[1]["cnt"], "1")   # 미분류: 이미지.png
        vid_files = self._api(f"/files?folder_id={vid_id}")["files"]
        self.assertEqual(sorted(f["file_name"] for f in vid_files),
                         ["로그.csv", "메모.txt"])
        no_overflow("07-bulk-move")
        shot("07-bulk-move")

        # 10. unclassified view
        page.click("#folder-chips .folder-pick[data-folder='unclassified']")
        wait("() => document.querySelectorAll('#files .file-card').length === 1")
        self.assertIn("미분류", page.inner_text("#file-count"))
        self.assertEqual(uid_of("이미지.png"), self.files_by_name["이미지.png"]["update_id"])
        no_overflow("08-unclassified")
        shot("08-unclassified")

        # 11. bulk move back to unclassified -> folder becomes empty
        page.click(f"#folder-chips .folder-pick[data-folder='{vid_id}']")
        wait("() => document.querySelectorAll('#files .file-card').length === 2")
        page.check(f"#file-check-{uid_memo}")
        page.check(f"#file-check-{uid_log}")
        wait("() => /2개 선택/.test(document.getElementById('file-selbar').textContent)")
        page.select_option("#bulk-folder-target", value="unclassified")
        page.click("#bulk-move-btn")
        wait("() => /2개 파일을 미분류로 옮겼어요/.test("
             "document.getElementById('folder-msg').textContent)")
        wait("() => document.querySelectorAll('#files .file-card').length === 0"
             " && /이 폴더는 비어 있어요/.test(document.getElementById('files').textContent)")
        self.assertEqual(len(self._api("/files?folder_id=unclassified")["files"]), 3)
        no_overflow("09-empty-folder")
        shot("09-empty-folder")

        # 12. rename the 보고서 folder (prompt)
        answers["prompt"].append("보고서 모음")
        page.click(f"#folder-chips .folder-chip[data-folder-id='{rep_id}'] "
                   ".folder-act:not(.danger)")
        wait("() => [...document.querySelectorAll('#folder-chips .fname')]"
             ".some(e => e.textContent === '보고서 모음')")
        m = msg()
        self.assertIn("ok", m["cls"])
        self.assertIn("'보고서 모음'", m["text"])
        self.assertEqual(
            self._api(f"/folders")["folders"][0]["name"], "보고서 모음")
        still = self._api(f"/files?folder_id={rep_id}")["files"]
        self.assertEqual([f["update_id"] for f in still], [uid_report])
        self.assertEqual(still[0]["folder_name"], "보고서 모음")
        no_overflow("10-renamed")
        shot("10-renamed")

        # 13. delete the folder -> files stay and return to unclassified
        answers["confirm"].append(True)
        page.click(f"#folder-chips .folder-chip[data-folder-id='{rep_id}'] "
                   ".folder-act.danger")
        wait("(id) => !document.querySelector("
             "'#folder-chips .folder-chip[data-folder-id=\"'+id+'\"]')", arg=rep_id)
        confirm_msgs = [d[1] for d in dialogs if d[0] == "confirm"]
        self.assertTrue(confirm_msgs, "delete did not ask for confirmation")
        self.assertIn("폴더만 삭제", confirm_msgs[-1])
        self.assertIn("미분류", confirm_msgs[-1])
        wait("() => { const e=document.getElementById('folder-msg');"
             " return e.classList.contains('ok') && /삭제했어요/.test(e.textContent); }")
        m = msg()
        self.assertIn("'보고서 모음' 폴더를 삭제했어요", m["text"])
        self.assertIn("1개는 미분류로 남았어요", m["text"])
        self.assertEqual([f["name"] for f in self._api("/folders")["folders"]], ["영상"])
        unclassified = self._api("/files?folder_id=unclassified")["files"]
        self.assertEqual(len(unclassified), 4)
        self.assertIn(uid_report, [f["update_id"] for f in unclassified])
        code, data = self._raw(f"/files/{uid_report}")
        self.assertEqual((code, data), (200, SEED_FILES["보고서.md"]))
        no_overflow("11-folder-deleted")
        shot("11-folder-deleted")

        # 13b. loading state while the folder query is in flight
        slow_pattern = re.compile(r".*/files\?folder_id=.*")

        def slow_route(route):
            time.sleep(0.5)
            route.continue_()

        page.route(slow_pattern, slow_route)
        page.click("#folder-chips .folder-pick[data-folder='unclassified']")
        wait("() => /불러오는 중/.test(document.getElementById('files').textContent)")
        self.assertEqual(page.inner_text("#file-count"), "불러오는 중…")
        wait("() => document.querySelectorAll('#files .file-card').length === 4")
        page.unroute(slow_pattern, slow_route)

        # 14. existing download button and preview still work after all moves
        page.click("#folder-chips .folder-pick[data-folder='all']")
        wait("() => document.querySelectorAll('#files .file-card').length === 4")
        uid = uid_of("보고서.md")
        with page.expect_download(timeout=10000) as dl:
            page.click(f"#file-card-{uid} .actions .btn:has-text('다운로드')")
        download = dl.value
        self.assertEqual(Path(download.path()).read_bytes(), SEED_FILES["보고서.md"])
        self.assertEqual(download.suggested_filename, "보고서.md")
        page.click(f"#pv-btn-{uid}")
        wait("() => { const m=document.getElementById('pv-modal');"
             " return m && m.style.display === 'flex' &&"
             " document.getElementById('pv-modal-body').textContent.includes('hello folder'); }")
        page.click("#pv-modal .pv-close")
        wait("() => document.getElementById('pv-modal').style.display === 'none'")
        code, data = self._raw(f"/files/{uid}?inline=1")
        self.assertEqual((code, data), (200, SEED_FILES["보고서.md"]))

        # 15. list error state + retry button
        pattern = re.compile(r".*/files\?folder_id=.*")

        def fail_route(route):
            route.fulfill(status=500, content_type="application/json",
                          body='{"error":"boom"}')

        page.route(pattern, fail_route)
        page.click(f"#folder-chips .folder-pick[data-folder='{vid_id}']")
        wait("() => /파일 목록을 불러오지 못했어요/.test("
             "document.getElementById('files').textContent)")
        self.assertEqual(page.inner_text("#file-count"), "파일 목록을 불러오지 못했어요")
        no_overflow("12-error-state")
        shot("12-error-state")
        page.unroute(pattern, fail_route)
        page.click("#files .actions .btn:has-text('다시 시도')")
        wait("() => /이 폴더는 비어 있어요/.test(document.getElementById('files').textContent)")
        page.click("#folder-chips .folder-pick[data-folder='all']")
        wait("() => document.querySelectorAll('#files .file-card').length === 4")

        # 16. another agent (not creator/admin) gets the friendly 403 message
        ctx2 = browser.new_context(viewport=viewport)
        page2 = ctx2.new_page()
        errs2 = []
        page2.on("pageerror", lambda e: errs2.append(str(e)))
        answers2 = {"prompt": ["남이 바꿈"], "confirm": [True]}

        def on_dialog2(d):
            if d.type == "prompt":
                d.accept(answers2["prompt"].pop(0))
            elif d.type == "confirm":
                d.accept() if answers2["confirm"].pop(0) else d.dismiss()
            else:
                d.accept()

        page2.on("dialog", on_dialog2)
        ctx2.add_init_script(
            "try{localStorage.setItem('gw_token', " + json.dumps(OTHER_TOKEN) + ");}"
            "catch(e){}")
        page2.goto(self.url + "/", wait_until="load", timeout=45000)
        page2.wait_for_function(
            "() => { const el=document.getElementById('folder-summary');"
            " return el && /폴더 \\d+개/.test(el.textContent); }", timeout=15000)
        page2.click('.nav[data-view="files"]')
        page2.wait_for_function(
            "(id) => !!document.querySelector('#folder-chips .folder-chip[data-folder-id=\"'+id+'\"]')",
            arg=vid_id, timeout=8000)
        with page2.expect_response(
                lambda r: r.request.method == "PATCH" and f"/folders/{vid_id}" in r.url
                and r.status == 403):
            page2.click(f"#folder-chips .folder-chip[data-folder-id='{vid_id}'] "
                        ".folder-act:not(.danger)")
        page2.wait_for_function(
            "() => { const e=document.getElementById('folder-msg');"
            " return e.classList.contains('err') && /만든 사람·관리자만/.test(e.textContent); }")
        with page2.expect_response(
                lambda r: r.request.method == "DELETE" and f"/folders/{vid_id}" in r.url
                and r.status == 403):
            page2.click(f"#folder-chips .folder-chip[data-folder-id='{vid_id}'] "
                        ".folder-act.danger")
        page2.wait_for_timeout(300)
        m2 = page2.evaluate(
            "() => { const e=document.getElementById('folder-msg');"
            " return {cls:e.className, text:e.textContent.trim()}; }")
        self.assertIn("err", m2["cls"])
        self.assertIn("만든 사람·관리자만", m2["text"])
        self.assertEqual([f["name"] for f in self._api("/folders")["folders"]], ["영상"])
        ctx2.close()

        # no script errors / CSP violations, and the phone layout never overflows
        self.assertEqual(errors, [], f"{prefix} page errors")
        self.assertEqual(errs2, [], f"{prefix} page errors (other agent)")
        csp = page.evaluate("() => window.__csp || []")
        self.assertEqual(csp, [], f"{prefix} CSP violations")
        no_overflow("13-final")
        ctx.close()


if __name__ == "__main__":
    unittest.main()
