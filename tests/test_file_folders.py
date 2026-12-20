"""File-vault folder tests for #804 (design #803).

Covers: migration (existing files preserved as unclassified, idempotent
init_db), folder CRUD, single/bulk file moves, folder/unclassified listing
with SQL-level filtering before LIMIT, permission/error matrix, and the
hard invariant that existing download links (/files/{update_id}) and bytes
never change across folder operations.
"""
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import gateway

ROOT = Path(__file__).resolve().parent.parent


class QuietHandler(gateway.Handler):
    def log_message(self, *_args):
        pass


LEGACY_JOB_UPDATES_DDL = """
CREATE TABLE job_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    agent TEXT NOT NULL,
    type TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    url TEXT,
    file_name TEXT,
    file_path TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    resolution TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
)
"""


class FileFolderMigrationTest(unittest.TestCase):
    """#804: init_db() adds file_folders + job_updates.folder_id without
    touching any pre-existing file row (all become unclassified, NULL)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gw-folder-mig-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name) / "data"
        self.data_dir.mkdir()
        self.db_path = self.data_dir / "gateway.db"
        tokens_path = self.data_dir / "tokens.json"
        tokens_path.write_text(json.dumps({"owner": "tok-owner"}))
        patches = (
            patch.object(gateway, "DB_PATH", self.db_path),
            patch.object(gateway, "TOKENS_PATH", tokens_path),
            patch.object(gateway, "SESSION_SECRET_PATH", None),
            patch.object(gateway, "DEMO", False),
            patch.dict(os.environ, {"GW_OWNER_CIDRS": "", "GW_DATA_DIR": "",
                                    "GW_NOTIFY_CMD": "",
                                    "GW_NOTIFY_WEBHOOK": ""}),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        # Pre-#804 schema: no file_folders, no folder_id column.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(LEGACY_JOB_UPDATES_DDL)
        rows = [
            (1, "pickle", "output", "old report", "파일 업로드 (11 bytes)",
             None, "a.md", "files/1/a.md", "open", None,
             "2026-12-01T10:00:00+09:00", None),
            (2, "guava", "output", "binary", "파일 업로드 (4 bytes)",
             None, "b.bin", "files/2/b.bin", "open", None,
             "2026-12-02T10:00:00+09:00", None),
            (3, "pickle", "decision", "which?", "body text",
             None, None, None, "open", None,
             "2026-12-03T10:00:00+09:00", None),
        ]
        conn.executemany(
            "INSERT INTO job_updates(job_id,agent,type,title,body,url,"
            "file_name,file_path,status,resolution,created_at,resolved_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()
        # Files on disk, untouched by the migration.
        (self.data_dir / "files" / "1").mkdir(parents=True)
        (self.data_dir / "files" / "2").mkdir(parents=True)
        (self.data_dir / "files" / "1" / "a.md").write_bytes(b"hello world")
        (self.data_dir / "files" / "2" / "b.bin").write_bytes(b"\x00\x01\x02\x03")

    def _rows(self):
        with gateway.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM job_updates ORDER BY id")]

    def test_migration_preserves_existing_files_as_unclassified(self):
        with gateway.db() as conn:
            before_cols = [r[1] for r in conn.execute(
                "PRAGMA table_info(job_updates)")]
        self.assertNotIn("folder_id", before_cols)
        before = self._rows()
        self.assertEqual(len(before), 3)

        gateway.init_db()

        after = self._rows()
        # Same rows, same values for every pre-existing column.
        self.assertEqual(len(after), len(before))
        for b, a in zip(before, after):
            for col in before_cols:
                self.assertEqual(a[col], b[col], col)
            # Existing rows default to unclassified (NULL) — no rewrite.
            self.assertIn("folder_id", a)
            self.assertIsNone(a["folder_id"])

        with gateway.db() as conn:
            cols = [r[1] for r in conn.execute(
                "PRAGMA table_info(job_updates)")]
            self.assertEqual(cols.count("folder_id"), 1)
            objs = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
            for name in ("file_folders", "file_folders_name_uq",
                         "file_folders_order", "job_updates_folder_id"):
                self.assertIn(name, objs)

        # Verification SQL from design #803 §2.4.
        with gateway.db() as conn:
            q = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
            self.assertEqual(q(
                "SELECT COUNT(*) FROM job_updates WHERE file_path IS NOT NULL"
                " AND file_path<>''"), 2)
            self.assertEqual(q(
                "SELECT COUNT(*) FROM job_updates WHERE file_path IS NOT NULL"
                " AND file_path<>'' AND folder_id IS NULL"), 2)
            self.assertEqual(q(
                "SELECT COUNT(*) FROM job_updates u LEFT JOIN file_folders f"
                " ON f.id = u.folder_id WHERE u.folder_id IS NOT NULL"
                " AND f.id IS NULL"), 0)

        # Disk files are exactly as they were.
        self.assertEqual(
            (self.data_dir / "files" / "1" / "a.md").read_bytes(),
            b"hello world")
        self.assertEqual(
            (self.data_dir / "files" / "2" / "b.bin").read_bytes(),
            b"\x00\x01\x02\x03")

    def test_init_db_twice_is_idempotent(self):
        gateway.init_db()
        first = self._rows()
        gateway.init_db()
        second = self._rows()
        self.assertEqual(first, second)
        with gateway.db() as conn:
            cols = [r[1] for r in conn.execute(
                "PRAGMA table_info(job_updates)")]
            self.assertEqual(cols.count("folder_id"), 1)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM file_folders").fetchone()[0], 0)

    def test_unique_root_name_index_blocks_duplicates(self):
        gateway.init_db()
        with gateway.db() as conn:
            conn.execute(
                "INSERT INTO file_folders(name,parent_id,scope,created_by,"
                "created_at,updated_at) VALUES('보고서',NULL,'shared',"
                "'pickle','t','t')")
            # Same name (root NULL parent) -> unique violation.
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO file_folders(name,parent_id,scope,"
                    "created_by,created_at,updated_at) VALUES('보고서',NULL,"
                    "'shared','pickle','t','t')")
            # Case-insensitive for ASCII (COLLATE NOCASE).
            conn.execute(
                "INSERT INTO file_folders(name,parent_id,scope,created_by,"
                "created_at,updated_at) VALUES('Report',NULL,'shared',"
                "'pickle','t','t')")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO file_folders(name,parent_id,scope,"
                    "created_by,created_at,updated_at) VALUES('report',NULL,"
                    "'shared','pickle','t','t')")


class FileFoldersApiTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gw-folders-")
        self.addCleanup(self.temp.cleanup)
        tmp_path = Path(self.temp.name)
        self.data_dir = tmp_path / "data"
        self.data_dir.mkdir()
        self.db_path = self.data_dir / "gateway.db"
        self.tokens_path = self.data_dir / "tokens.json"
        self.tokens_path.write_text(json.dumps({
            "owner": "tok-owner", "coordinator": "tok-coord",
            "worker": "tok-worker", "stranger": "tok-stranger",
            "admin": "tok-admin"}))
        patches = (
            patch.object(gateway, "DB_PATH", self.db_path),
            patch.object(gateway, "TOKENS_PATH", self.tokens_path),
            patch.object(gateway, "SESSION_SECRET_PATH", None),
            patch.object(gateway, "DEMO", False),
            patch.dict(os.environ, {"GW_OWNER_CIDRS": "", "GW_DATA_DIR": "",
                                    "GW_NOTIFY_CMD": "",
                                    "GW_NOTIFY_WEBHOOK": ""}),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        gateway.init_db()
        with gateway.db() as conn:
            ts = gateway.now_iso()
            for aid in ("worker", "stranger", "coordinator"):
                conn.execute(
                    "INSERT OR IGNORE INTO agents(id,name,status,last_seen)"
                    " VALUES(?,?,'idle',?)", (aid, aid.title(), ts))
            conn.execute(
                "INSERT OR IGNORE INTO agents(id,name,status,last_seen,"
                "is_admin) VALUES('admin','Admin','idle',?,1)", (ts,))
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0),
                                                  QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self._reset_counters)
        self.port = self.server.server_port

    def _reset_counters(self):
        gateway._active_upload_writes = 0
        gateway._active_single_bytes = 0
        gateway.stop_upload_cleanup_thread()
        with gateway._upload_locks_guard:
            gateway._upload_locks.clear()

    # -- helpers -----------------------------------------------------------
    def _req(self, path, method="GET", body=None, token="tok-owner",
             content_type="application/json"):
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {"User-Agent": "folder-test/1.0"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None and isinstance(body, (dict, list)):
            data = json.dumps(body).encode()
            headers["Content-Type"] = content_type
        else:
            data = body
            if data is not None and content_type:
                headers["Content-Type"] = content_type
        req = Request(url, method=method, data=data, headers=headers)
        try:
            with urlopen(req, timeout=20) as res:
                return res.status, res.headers, res.read()
        except HTTPError as res:
            with res:
                return res.code, res.headers, res.read()

    def _json(self, path, method="GET", body=None, token="tok-owner"):
        code, _, raw = self._req(path, method=method, body=body, token=token)
        return code, json.loads(raw or b"{}")

    def _raw_post(self, path, payload, token="tok-owner"):
        req = Request(f"http://127.0.0.1:{self.port}{path}", method="POST",
                      data=payload, headers={
                          "Authorization": f"Bearer {token}",
                          "Content-Type": "application/octet-stream",
                          "User-Agent": "folder-test/1.0"})
        try:
            with urlopen(req, timeout=20) as res:
                return res.status, res.read()
        except HTTPError as res:
            with res:
                return res.code, res.read()

    def _job(self, token="tok-owner", to_agent="coordinator"):
        self._job_seq = getattr(self, "_job_seq", 0) + 1
        code, r = self._json("/jobs", method="POST", token=token, body={
            "to_agent": to_agent, "kind": "goal",
            "title": f"folder test job {self._job_seq}",
            "acceptance": "files organised"})
        self.assertEqual(code, 201, r)
        return r["job"]["id"]

    def _upload(self, job, name="file.txt", data=b"hello folder",
                token="tok-owner"):
        code, raw = self._raw_post(
            f"/jobs/{job}/files?name={name}&title={name}", data, token=token)
        self.assertEqual(code, 201, raw)
        return json.loads(raw)

    def _folder(self, name, token="tok-owner", **extra):
        body = {"name": name, **extra}
        code, r = self._json("/folders", method="POST", token=token,
                             body=body)
        self.assertEqual(code, 201, r)
        return r["folder"]

    def _row(self, update_id):
        with gateway.db() as conn:
            return dict(conn.execute(
                "SELECT * FROM job_updates WHERE id=?",
                (update_id,)).fetchone())

    def _all_files(self):
        with gateway.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM job_updates WHERE file_path IS NOT NULL"
                " AND file_path<>'' ORDER BY id")]

    # -- 1. list / create --------------------------------------------------
    def test_list_folders_empty_and_after_create(self):
        job = self._job()
        self._upload(job, "one.txt")
        code, r = self._json("/folders")
        self.assertEqual(code, 200)
        self.assertEqual(r, {"folders": [],
                             "unclassified": {"file_count": 1},
                             "max_depth": 1})

        folder = self._folder(" 보고서 ")
        self.assertEqual(folder["name"], "보고서")  # trimmed
        self.assertIsNone(folder["parent_id"])
        self.assertEqual(folder["depth"], 1)
        self.assertEqual(folder["scope"], "shared")
        self.assertIsNone(folder["owner_agent"])
        self.assertEqual(folder["created_by"], "owner")
        self.assertEqual(folder["sort_order"], 0)
        self.assertEqual(folder["file_count"], 0)
        self.assertTrue(folder["created_at"])
        self.assertTrue(folder["updated_at"])

        code, r = self._json("/folders")
        self.assertEqual(code, 200)
        self.assertEqual(len(r["folders"]), 1)
        self.assertEqual(r["folders"][0]["id"], folder["id"])
        self.assertEqual(r["unclassified"], {"file_count": 1})
        self.assertEqual(r["max_depth"], 1)

    def test_create_folder_validation_errors(self):
        cases = [
            ({}, 400, "name is required"),
            ({"name": ""}, 400, "name is required"),
            ({"name": "   "}, 400, "name is required"),
            ({"name": "x" * 61}, 400, "name too long (max 60)"),
            ({"name": "a/b"}, 400, "name contains invalid characters"),
            ({"name": "a\\b"}, 400, "name contains invalid characters"),
            ({"name": "."}, 400, "name contains invalid characters"),
            ({"name": ".."}, 400, "name contains invalid characters"),
            ({"name": "bad\x01name"}, 400,
             "name contains invalid characters"),
            ({"name": "ok", "parent_id": 5}, 400,
             "nested folders are not supported (max_depth=1)"),
            ({"name": "ok", "sort_order": "first"}, 400,
             "sort_order must be an integer"),
            ({"name": "ok", "sort_order": True}, 400,
             "sort_order must be an integer"),
        ]
        for body, status, msg in cases:
            code, r = self._json("/folders", method="POST", body=body)
            self.assertEqual(code, status, (body, r))
            self.assertEqual(r["error"], msg, body)
            if "parent_id" in body:
                self.assertEqual(r["max_depth"], 1)
        # Boundary: exactly 60 chars is accepted.
        code, r = self._json("/folders", method="POST",
                             body={"name": "가" * 60})
        self.assertEqual(code, 201, r)
        self.assertEqual(len(r["folder"]["name"]), 60)
        # Explicit null parent_id is allowed (root).
        code, r = self._json("/folders", method="POST",
                             body={"name": "root-ok", "parent_id": None})
        self.assertEqual(code, 201, r)

    def test_duplicate_folder_name_returns_409_with_existing_id(self):
        first = self._folder("Report")
        code, r = self._json("/folders", method="POST", body={"name": "report"})
        self.assertEqual(code, 409, r)
        self.assertEqual(r["error"], "folder name already exists")
        self.assertEqual(r["existing_id"], first["id"])
        # Korean duplicate (trimmed) too.
        kr = self._folder("보고서")
        code, r = self._json("/folders", method="POST", body={"name": " 보고서 "})
        self.assertEqual(code, 409, r)
        self.assertEqual(r["existing_id"], kr["id"])

    def test_folder_listing_order_sort_order_then_name(self):
        c = self._folder("C", sort_order=2)
        b = self._folder("b", sort_order=0)
        a = self._folder("A", sort_order=0)
        z = self._folder("Z", sort_order=-1)
        code, r = self._json("/folders")
        self.assertEqual(code, 200)
        self.assertEqual([f["id"] for f in r["folders"]],
                         [z["id"], a["id"], b["id"], c["id"]])

    # -- 2. update / delete ------------------------------------------------
    def test_update_folder_rename_sort_order_and_errors(self):
        f1 = self._folder("old-name")
        f2 = self._folder("other")

        # creator renames + reorders
        code, r = self._json(f"/folders/{f1['id']}", method="PATCH",
                             body={"name": "new-name", "sort_order": 5})
        self.assertEqual(code, 200, r)
        self.assertTrue(r["ok"])
        self.assertEqual(r["folder"]["name"], "new-name")
        self.assertEqual(r["folder"]["sort_order"], 5)
        self.assertEqual(r["folder"]["file_count"], 0)

        # duplicate rename -> 409 with existing_id
        code, r = self._json(f"/folders/{f1['id']}", method="PATCH",
                             body={"name": "OTHER"})
        self.assertEqual(code, 409, r)
        self.assertEqual(r["existing_id"], f2["id"])
        # renaming to its own name (case change) is fine
        code, r = self._json(f"/folders/{f1['id']}", method="PATCH",
                             body={"name": "New-Name"})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["folder"]["name"], "New-Name")

        # nothing to update / bad fields
        code, r = self._json(f"/folders/{f1['id']}", method="PATCH", body={})
        self.assertEqual(code, 400, r)
        self.assertEqual(r["error"], "nothing to update")
        code, r = self._json(f"/folders/{f1['id']}", method="PATCH",
                             body={"sort_order": "x"})
        self.assertEqual(code, 400, r)
        self.assertEqual(r["error"], "sort_order must be an integer")
        code, r = self._json(f"/folders/{f1['id']}", method="PATCH",
                             body={"parent_id": f2["id"]})
        self.assertEqual(code, 400, r)
        self.assertEqual(r["error"],
                         "nested folders are not supported (max_depth=1)")
        code, r = self._json(f"/folders/{f1['id']}", method="PATCH",
                             body={"name": ""})
        self.assertEqual(code, 400, r)
        self.assertEqual(r["error"], "name is required")
        code, r = self._json(f"/folders/{f1['id']}", method="PATCH",
                             body={"name": "a/b"})
        self.assertEqual(code, 400, r)
        self.assertEqual(r["error"], "name contains invalid characters")

        # missing folder -> 404
        code, r = self._json("/folders/99999", method="PATCH",
                             body={"name": "ghost"})
        self.assertEqual(code, 404, r)
        self.assertEqual(r["error"], "folder not found")
        self.assertEqual(r["folder_id"], 99999)

        # created_by may modify (worker creates, worker renames)
        wf = self._folder("worker-folder", token="tok-worker")
        code, r = self._json(f"/folders/{wf['id']}", method="PATCH",
                             token="tok-worker", body={"name": "wf2"})
        self.assertEqual(code, 200, r)
        # ... but others (even coordinator/stranger) get 403; admin/owner can
        for tok in ("tok-coord", "tok-stranger"):
            code, r = self._json(f"/folders/{wf['id']}", method="PATCH",
                                 token=tok, body={"name": "hijack"})
            self.assertEqual(code, 403, (tok, r))
            self.assertEqual(r["error"],
                             "not allowed to modify this folder")
        for tok in ("tok-admin", "tok-owner"):
            code, r = self._json(f"/folders/{wf['id']}", method="PATCH",
                                 token=tok,
                                 body={"name": f"ok-{tok[-1]}"})
            self.assertEqual(code, 200, (tok, r))

    def test_delete_folder_returns_files_to_unclassified_and_keeps_files(self):
        job = self._job()
        up1 = self._upload(job, "a.md", b"# A")
        up2 = self._upload(job, "b.txt", b"BBB")
        keep = self._upload(job, "keep.txt", b"keep")
        f = self._folder("보고서")
        code, r = self._json(f"/folders/{f['id']}/files", method="POST",
                             body={"update_ids": [up1["update_id"],
                                                  up2["update_id"]]})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["count"], 2)
        disk1 = self.data_dir / self._row(up1["update_id"])["file_path"]
        disk2 = self.data_dir / self._row(up2["update_id"])["file_path"]
        before_rows = self._all_files()
        rows_before = len(self._all_files())

        code, r = self._json(f"/folders/{f['id']}", method="DELETE")
        self.assertEqual(code, 200, r)
        self.assertEqual(r, {"ok": True, "id": f["id"],
                             "unclassified_files": 2})

        # Folder gone, second delete -> 404.
        code, r = self._json("/folders")
        self.assertEqual(r["folders"], [])
        self.assertEqual(r["unclassified"]["file_count"], 3)
        code, r = self._json(f"/folders/{f['id']}", method="DELETE")
        self.assertEqual(code, 404, r)
        self.assertEqual(r["error"], "folder not found")

        # Job update rows and disk files untouched; only folder_id reset.
        after_rows = self._all_files()
        self.assertEqual(len(after_rows), rows_before)
        for b, a in zip(before_rows, after_rows):
            self.assertIsNone(a["folder_id"])
            for col in ("id", "job_id", "agent", "type", "title", "body",
                        "url", "file_name", "file_path", "status",
                        "resolution", "created_at", "resolved_at"):
                self.assertEqual(a[col], b[col], col)
        self.assertTrue(disk1.exists())
        self.assertTrue(disk2.exists())
        self.assertEqual(disk1.read_bytes(), b"# A")
        self.assertEqual(disk2.read_bytes(), b"BBB")
        self.assertEqual(self._row(keep["update_id"])["folder_id"], None)

        # Download still works with the same bytes.
        for up, raw in ((up1, b"# A"), (up2, b"BBB")):
            code, _, body = self._req(f"/files/{up['update_id']}")
            self.assertEqual(code, 200)
            self.assertEqual(body, raw)

    def test_delete_folder_permissions_and_401(self):
        wf = self._folder("worker-folder", token="tok-worker")
        for tok in ("tok-coord", "tok-stranger"):
            code, r = self._json(f"/folders/{wf['id']}", method="DELETE",
                                 token=tok)
            self.assertEqual(code, 403, (tok, r))
            self.assertEqual(r["error"],
                             "not allowed to modify this folder")
        # admin may delete
        code, r = self._json(f"/folders/{wf['id']}", method="DELETE",
                             token="tok-admin")
        self.assertEqual(code, 200, r)
        code, r = self._json("/folders/424242", method="DELETE")
        self.assertEqual(code, 404, r)

    # -- 3. move single / bulk ---------------------------------------------
    def test_move_file_single_and_back_to_unclassified_is_idempotent(self):
        job = self._job()
        up = self._upload(job, "a.md", b"# A")
        uid = up["update_id"]
        f = self._folder("보고서")

        code, r = self._json(f"/files/{uid}/folder", method="PATCH",
                             body={"folder_id": f["id"]})
        self.assertEqual(code, 200, r)
        self.assertEqual(r, {"ok": True, "update_id": uid,
                             "folder_id": f["id"],
                             "folder_name": "보고서",
                             "download": f"/files/{uid}"})
        self.assertEqual(self._row(uid)["folder_id"], f["id"])
        # GET /jobs/{id}/updates exposes folder_id automatically (SELECT *)
        code, r = self._json(f"/jobs/{job}/updates")
        self.assertIn("folder_id", r["updates"][0])
        self.assertEqual(r["updates"][0]["folder_id"], f["id"])

        # Moving to the same folder again: idempotent 200, no error.
        code, r = self._json(f"/files/{uid}/folder", method="PATCH",
                             body={"folder_id": f["id"]})
        self.assertEqual(code, 200, r)
        self.assertEqual(self._row(uid)["folder_id"], f["id"])

        code, r = self._json("/folders")
        self.assertEqual(r["folders"][0]["file_count"], 1)
        self.assertEqual(r["unclassified"]["file_count"], 0)

        # Back to unclassified.
        code, r = self._json(f"/files/{uid}/folder", method="PATCH",
                             body={"folder_id": None})
        self.assertEqual(code, 200, r)
        self.assertIsNone(r["folder_id"])
        self.assertIsNone(r["folder_name"])
        self.assertEqual(r["download"], f"/files/{uid}")
        self.assertIsNone(self._row(uid)["folder_id"])

    def test_move_file_validation_errors(self):
        job = self._job()
        up = self._upload(job, "a.md", b"# A")
        uid = up["update_id"]
        f = self._folder("F")
        # non-file update (plain answer block)
        code, r = self._json(f"/jobs/{job}/updates", method="POST", body={
            "type": "answer", "title": "note", "body": "not a file"})
        self.assertEqual(code, 201, r)
        note_id = r.get("update_id") or r.get("id")

        for body in ({}, {"folder_id": True}, {"folder_id": "1"},
                     {"folder_id": -1}, {"folder_id": 1.5},
                     {"folder_id": []}):
            code, r = self._json(f"/files/{uid}/folder", method="PATCH",
                                 body=body)
            self.assertEqual(code, 400, (body, r))
            self.assertEqual(r["error"],
                             "folder_id must be an integer or null")
        code, r = self._json("/files/9999999/folder", method="PATCH",
                             body={"folder_id": f["id"]})
        self.assertEqual(code, 404, r)
        self.assertEqual(r["error"], "update not found")
        self.assertEqual(r["update_id"], 9999999)

        code, r = self._json(f"/files/{note_id}/folder", method="PATCH",
                             body={"folder_id": f["id"]})
        self.assertEqual(code, 400, r)
        self.assertEqual(r["error"], "update is not a file")
        self.assertEqual(r["update_id"], note_id)

        code, r = self._json(f"/files/{uid}/folder", method="PATCH",
                             body={"folder_id": 88888})
        self.assertEqual(code, 404, r)
        self.assertEqual(r["error"], "folder not found")
        self.assertEqual(r["folder_id"], 88888)
        self.assertIsNone(self._row(uid)["folder_id"])

    def test_move_file_permissions(self):
        # job1: owner (from) -> coordinator (to); owner uploads
        job1 = self._job()
        up1 = self._upload(job1, "owner.txt", b"1", token="tok-owner")
        # job2: coordinator (from) -> worker (to); coordinator uploads
        job2 = self._job(token="tok-coord", to_agent="worker")
        up2 = self._upload(job2, "coord.txt", b"2", token="tok-coord")
        f = self._folder("F")

        # stranger: no relation at all -> 403
        code, r = self._json(f"/files/{up1['update_id']}/folder",
                             method="PATCH", token="tok-stranger",
                             body={"folder_id": f["id"]})
        self.assertEqual(code, 403, r)
        self.assertEqual(r["error"], "no write permission for this file")
        self.assertIsNone(self._row(up1["update_id"])["folder_id"])

        # admin is not a job writer -> 403 (per #793 matrix)
        code, r = self._json(f"/files/{up1['update_id']}/folder",
                             method="PATCH", token="tok-admin",
                             body={"folder_id": f["id"]})
        self.assertEqual(code, 403, r)

        # to_agent (coordinator) of job1 may move job1's file
        code, r = self._json(f"/files/{up1['update_id']}/folder",
                             method="PATCH", token="tok-coord",
                             body={"folder_id": f["id"]})
        self.assertEqual(code, 200, r)
        # to_agent (worker) of job2 may move job2's file (uploaded by coord)
        code, r = self._json(f"/files/{up2['update_id']}/folder",
                             method="PATCH", token="tok-worker",
                             body={"folder_id": f["id"]})
        self.assertEqual(code, 200, r)
        # from_agent (coordinator) of job2 may move it too
        code, r = self._json(f"/files/{up2['update_id']}/folder",
                             method="PATCH", token="tok-coord",
                             body={"folder_id": None})
        self.assertEqual(code, 200, r)

        # uploader rule: a legacy row uploaded by an unrelated agent
        with gateway.db() as conn:
            conn.execute(
                "UPDATE job_updates SET agent='worker' WHERE id=?",
                (up1["update_id"],))
        code, r = self._json(f"/files/{up1['update_id']}/folder",
                             method="PATCH", token="tok-worker",
                             body={"folder_id": None})
        self.assertEqual(code, 200, r)

    def test_bulk_move_and_atomic_errors(self):
        job1 = self._job()
        a = self._upload(job1, "a.md", b"a")["update_id"]
        b = self._upload(job1, "b.md", b"b")["update_id"]
        c2 = self._upload(job1, "c.md", b"c")["update_id"]
        job2 = self._job(token="tok-coord", to_agent="worker")
        w = self._upload(job2, "w.md", b"w", token="tok-coord")["update_id"]
        code, r = self._json(f"/jobs/{job1}/updates", method="POST", body={
            "type": "answer", "title": "note", "body": "text"})
        note_id = r.get("update_id") or r.get("id")
        f = self._folder("일괄")

        # success (dedupe + response shape)
        code, r = self._json(f"/folders/{f['id']}/files", method="POST",
                             body={"update_ids": [a, b, a, w]})
        self.assertEqual(code, 200, r)
        self.assertEqual(r, {"ok": True, "folder_id": f["id"],
                             "folder_name": "일괄",
                             "moved": [a, b, w], "count": 3})
        for uid in (a, b, w):
            self.assertEqual(self._row(uid)["folder_id"], f["id"])
        self.assertIsNone(self._row(c2)["folder_id"])

        # reset
        code, r = self._json(f"/folders/{f['id']}/files", method="POST",
                             body={"update_ids": [a, b, w]})
        self.assertEqual(code, 200, r)
        self._json(f"/folders/{f['id']}", method="DELETE")

        # format errors
        for body in ({"update_ids": []}, {"update_ids": "1"},
                     {"update_ids": [1, "2"]}, {"update_ids": [True]},
                     {"update_ids": [-3]}, {}):
            code, r = self._json(f"/folders/{f['id']}/files", method="POST",
                                 body=body)
            self.assertEqual(code, 400, (body, r))
            self.assertEqual(
                r["error"],
                "update_ids must be a non-empty list of integers (max 200)")
        # > 200 ids (format check before DB)
        code, r = self._json(f"/folders/{f['id']}/files", method="POST",
                             body={"update_ids": list(range(1, 202))})
        self.assertEqual(code, 400, r)

        # missing folder -> 404
        code, r = self._json("/folders/7777/files", method="POST",
                             body={"update_ids": [a]})
        self.assertEqual(code, 404, r)
        self.assertEqual(r["error"], "folder not found")

        # atomic: one bad id aborts everything
        f = self._folder("atomic")
        code, r = self._json(f"/folders/{f['id']}/files", method="POST",
                             body={"update_ids": [a, 9876543]})
        self.assertEqual(code, 404, r)
        self.assertEqual(r["error"], "update not found")
        self.assertEqual(r["update_id"], 9876543)
        self.assertIsNone(self._row(a)["folder_id"])

        code, r = self._json(f"/folders/{f['id']}/files", method="POST",
                             body={"update_ids": [a, note_id]})
        self.assertEqual(code, 400, r)
        self.assertEqual(r["error"], "update is not a file")
        self.assertEqual(r["update_id"], note_id)
        self.assertIsNone(self._row(a)["folder_id"])

        # atomic permission: worker may move w (to_agent job2) but not a
        code, r = self._json(f"/folders/{f['id']}/files", method="POST",
                             token="tok-worker",
                             body={"update_ids": [w, a]})
        self.assertEqual(code, 403, r)
        self.assertEqual(r["error"], "no write permission for this file")
        self.assertEqual(r["update_id"], a)
        self.assertIsNone(self._row(w)["folder_id"])
        self.assertIsNone(self._row(a)["folder_id"])

        # worker moving only w succeeds
        code, r = self._json(f"/folders/{f['id']}/files", method="POST",
                             token="tok-worker", body={"update_ids": [w]})
        self.assertEqual(code, 200, r)
        self.assertEqual(self._row(w)["folder_id"], f["id"])

    # -- 4. GET /files folder filter --------------------------------------
    def test_get_files_folder_filter_and_additive_fields(self):
        job = self._job()
        a = self._upload(job, "a.md", b"a")["update_id"]
        b = self._upload(job, "b.png", b"b")["update_id"]
        c = self._upload(job, "c.txt", b"c")["update_id"]
        f = self._folder("문서")
        self._json(f"/folders/{f['id']}/files", method="POST",
                   body={"update_ids": [a, b]})

        # default (no filter): same list as before + folder fields + total
        code, r = self._json("/files")
        self.assertEqual(code, 200)
        self.assertEqual(r["total"], 3)
        self.assertEqual([x["update_id"] for x in r["files"]], [c, b, a])
        for item in r["files"]:
            for key in ("update_id", "job_id", "job_title", "agent", "title",
                        "file_name", "size", "kind", "ext", "created_at",
                        "download", "folder_id", "folder_name"):
                self.assertIn(key, item)
            self.assertEqual(item["download"],
                             f"/files/{item['update_id']}")
            self.assertNotIn("folder", r)

        # integer folder id
        code, r = self._json(f"/files?folder_id={f['id']}")
        self.assertEqual(code, 200)
        self.assertEqual([x["update_id"] for x in r["files"]], [b, a])
        self.assertEqual(r["total"], 2)
        self.assertEqual(r["folder"], {"id": f["id"], "name": "문서"})
        self.assertTrue(all(x["folder_id"] == f["id"] for x in r["files"]))
        self.assertTrue(all(x["folder_name"] == "문서" for x in r["files"]))

        # unclassified (aliases none)
        for q in ("unclassified", "none"):
            code, r = self._json(f"/files?folder_id={q}")
            self.assertEqual(code, 200, r)
            self.assertEqual([x["update_id"] for x in r["files"]], [c])
            self.assertEqual(r["total"], 1)
            self.assertEqual(r["folder"], "unclassified")
            self.assertIsNone(r["files"][0]["folder_id"])
            self.assertIsNone(r["files"][0]["folder_name"])

        # q/kind still work on top of folder filter
        code, r = self._json(f"/files?folder_id={f['id']}&kind=image")
        self.assertEqual([x["update_id"] for x in r["files"]], [b])
        code, r = self._json(f"/files?folder_id={f['id']}&kind=doc")
        self.assertEqual([x["update_id"] for x in r["files"]], [a])
        code, r = self._json(f"/files?folder_id={f['id']}&q=b.png")
        self.assertEqual([x["update_id"] for x in r["files"]], [b])

        # limit/offset
        code, r = self._json(f"/files?limit=1&offset=1")
        self.assertEqual([x["update_id"] for x in r["files"]], [b])
        self.assertEqual(r["total"], 3)
        code, r = self._json("/files?limit=0")
        self.assertEqual(code, 400, r)
        code, r = self._json("/files?offset=-1")
        self.assertEqual(code, 400, r)

    def test_get_files_invalid_folder_filters(self):
        for bad in ("abc", "-1"):
            code, r = self._json(f"/files?folder_id={bad}")
            self.assertEqual(code, 400, (bad, r))
            self.assertEqual(r["error"], "invalid folder_id")
        code, r = self._json("/files?folder_id=4242")
        self.assertEqual(code, 404, r)
        self.assertEqual(r["error"], "folder not found")
        self.assertEqual(r["folder_id"], 4242)

    def test_folder_filter_applies_before_limit_old_file_visible(self):
        # Insert 505 file rows directly (fast) -> the oldest sits far outside
        # the default latest-500 window.
        job = self._job()
        base = self.data_dir / "files" / str(job)
        base.mkdir(parents=True, exist_ok=True)
        ts = gateway.now_iso()
        with gateway.db() as conn:
            for i in range(505):
                name = f"f{i:03d}.txt"
                (base / name).write_bytes(f"payload-{i}".encode())
                conn.execute(
                    "INSERT INTO job_updates(job_id,agent,type,title,body,"
                    "file_name,file_path,status,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (job, "owner", "output", name,
                     f"파일 업로드 ({len(f'payload-{i}')} bytes)",
                     name, f"files/{job}/{name}", "open", ts))
        files = self._all_files()
        self.assertEqual(len(files), 505)
        oldest = files[0]["id"]
        newest = files[-1]["id"]

        # Without a filter, the oldest is outside the returned 500.
        code, r = self._json("/files")
        self.assertEqual(code, 200)
        self.assertEqual(len(r["files"]), 500)
        self.assertEqual(r["total"], 505)
        self.assertNotIn(oldest, [x["update_id"] for x in r["files"]])
        self.assertIn(newest, [x["update_id"] for x in r["files"]])

        f = self._folder("오래된 것들")
        code, r = self._json(f"/files/{oldest}/folder", method="PATCH",
                             body={"folder_id": f["id"]})
        self.assertEqual(code, 200, r)

        # The folder view finds the oldest file -> filter ran in SQL before
        # LIMIT (a Python-side filter after LIMIT would have lost it).
        code, r = self._json(f"/files?folder_id={f['id']}")
        self.assertEqual(code, 200, r)
        self.assertEqual([x["update_id"] for x in r["files"]], [oldest])
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["files"][0]["folder_name"], "오래된 것들")

        # unclassified total excludes the moved one.
        code, r = self._json("/files?folder_id=unclassified&limit=10")
        self.assertEqual(code, 200)
        self.assertEqual(r["total"], 504)
        self.assertNotIn(oldest, [x["update_id"] for x in r["files"]])

        # Old file still downloads with the same bytes.
        code, _, body = self._req(f"/files/{oldest}")
        self.assertEqual(code, 200)
        self.assertEqual(body, b"payload-0")

    # -- 5. link invariance ------------------------------------------------
    def test_download_link_invariant_across_folder_operations(self):
        job1 = self._job()
        job2 = self._job(token="tok-coord", to_agent="worker")
        old = self._upload(job1, "old.md", b"# old document\n" * 50)
        new = self._upload(job2, "new.bin", bytes(range(256)) * 4)
        samples = [(old, b"# old document\n" * 50, job1),
                   (new, bytes(range(256)) * 4, job2)]

        def snapshot():
            state = {}
            for up, expected, _job in samples:
                uid = up["update_id"]
                code, headers, body = self._req(f"/files/{uid}")
                self.assertEqual(code, 200)
                self.assertEqual(body, expected)
                code2, _, inline = self._req(f"/files/{uid}?inline=1")
                self.assertEqual(code2, 200)
                self.assertEqual(inline, expected)
                row = self._row(uid)
                disk = self.data_dir / row["file_path"]
                self.assertTrue(disk.exists())
                self.assertEqual(disk.read_bytes(), expected)
                state[uid] = {
                    "sha": hashlib.sha256(body).hexdigest(),
                    "row": {k: row[k] for k in (
                        "id", "job_id", "agent", "type", "title", "body",
                        "url", "file_name", "file_path", "status",
                        "resolution", "created_at", "resolved_at")},
                    "disk": disk,
                    "download": f"/files/{uid}",
                }
            return state

        base = snapshot()
        # Listing carries the canonical download URL before any folder op.
        code, r = self._json("/files")
        listing = {x["update_id"]: x for x in r["files"]}
        for up, _e, _j in samples:
            self.assertEqual(listing[up["update_id"]]["download"],
                             f"/files/{up['update_id']}")

        f = self._folder("보관함")
        self.assertEqual(snapshot(), base)                      # after create
        code, r = self._json(f"/folders/{f['id']}", method="PATCH",
                             body={"name": "보관함-이름변경"})
        self.assertEqual(code, 200, r)
        self.assertEqual(snapshot(), base)                      # after rename

        for up, _e, _j in samples:
            code, r = self._json(f"/files/{up['update_id']}/folder",
                                 method="PATCH",
                                 body={"folder_id": f["id"]})
            self.assertEqual(code, 200, r)
            self.assertEqual(r["download"], f"/files/{up['update_id']}")
            self.assertEqual(snapshot(), base)                  # after move
            code, r = self._json(f"/files?folder_id={f['id']}")
            self.assertIn(up["update_id"],
                          [x["update_id"] for x in r["files"]])
            for x in r["files"]:
                if x["update_id"] == up["update_id"]:
                    self.assertEqual(x["download"], f"/files/{up['update_id']}")

        code, r = self._json(f"/folders/{f['id']}", method="PATCH",
                             body={"name": "최종이름"})
        self.assertEqual(code, 200, r)
        self.assertEqual(snapshot(), base)                      # renamed again

        code, r = self._json(f"/folders/{f['id']}", method="DELETE")
        self.assertEqual(code, 200, r)
        self.assertEqual(r["unclassified_files"], 2)
        after = snapshot()
        self.assertEqual(after, base)                           # after delete
        for up, _e, _j in samples:
            uid = up["update_id"]
            self.assertEqual(self._row(uid)["folder_id"], None)
            self.assertEqual(after[uid]["row"]["file_path"],
                             base[uid]["row"]["file_path"])
            self.assertEqual(after[uid]["sha"], base[uid]["sha"])

        # Listing again still exposes the identical download URL.
        code, r = self._json("/files?folder_id=unclassified")
        listing = {x["update_id"]: x for x in r["files"]}
        for up, _e, _j in samples:
            self.assertEqual(listing[up["update_id"]]["download"],
                             f"/files/{up['update_id']}")
            self.assertIsNone(listing[up["update_id"]]["folder_id"])

    # -- 6. upload regression ---------------------------------------------
    def test_upload_single_and_chunked_create_unclassified_files(self):
        job = self._job()
        # single-request upload
        single = self._upload(job, "single.md", b"# single")
        row = self._row(single["update_id"])
        self.assertEqual(row["file_path"],
                         f"files/{job}/{single['file_name']}")
        self.assertIsNone(row["folder_id"])
        self.assertEqual(single["download"], f"/files/{single['update_id']}")
        # chunked upload (small, single chunk)
        payload = b"chunked-bytes"
        code, _, raw = self._req(f"/jobs/{job}/uploads", method="POST",
                                 body={"name": "chunked.txt",
                                       "title": "chunked",
                                       "size": len(payload)})
        self.assertEqual(code, 201, raw)
        up_id = json.loads(raw)["upload_id"]
        code, raw = self._raw_post(
            f"/jobs/{job}/uploads/{up_id}?offset=0", payload)
        self.assertEqual(code, 200, raw)
        code, _, raw = self._req(f"/jobs/{job}/uploads/{up_id}/complete",
                                 method="POST", body={})
        self.assertEqual(code, 201, raw)
        done = json.loads(raw)
        row = self._row(done["update_id"])
        self.assertEqual(row["file_path"],
                         f"files/{job}/{done['file_name']}")
        self.assertIsNone(row["folder_id"])
        self.assertEqual(done["download"], f"/files/{done['update_id']}")

        code, r = self._json("/files?folder_id=unclassified")
        self.assertEqual(sorted(x["update_id"] for x in r["files"]),
                         sorted([single["update_id"], done["update_id"]]))
        self.assertTrue(all(x["folder_id"] is None for x in r["files"]))

    # -- 7. demo / unauthenticated ---------------------------------------
    def test_unauthenticated_requests_are_401(self):
        for method, path, body in (
                ("GET", "/folders", None),
                ("POST", "/folders", {"name": "x"}),
                ("PATCH", "/folders/1", {"name": "y"}),
                ("DELETE", "/folders/1", None),
                ("PATCH", "/files/1/folder", {"folder_id": None}),
                ("POST", "/folders/1/files", {"update_ids": [1]}),
                ("GET", "/files?folder_id=unclassified", None)):
            code, r = self._json(path, method=method, body=body, token=None)
            self.assertEqual(code, 401, (method, path, r))
            self.assertEqual(r["error"], "unauthorized")

    def test_demo_mode_blocks_folder_writes(self):
        with patch.object(gateway, "DEMO", True):
            code, r = self._json("/folders")
            self.assertEqual(code, 200, r)  # DEMO read is allowed
            for method, path, body in (
                    ("POST", "/folders", {"name": "x"}),
                    ("POST", "/folders/1/files", {"update_ids": [1]}),
                    ("PATCH", "/folders/1", {"name": "y"}),
                    ("PATCH", "/files/1/folder", {"folder_id": None}),
                    ("DELETE", "/folders/1", None)):
                code, r = self._json(path, method=method, body=body)
                self.assertEqual(code, 403, (method, path, r))
                self.assertEqual(r["error"], "demo mode is read-only")


if __name__ == "__main__":
    unittest.main()
