"""Permission, resource-guard, expiry and cleanup-sweeper tests for the
chunked upload path (#793, follow-up to #779/#780 HOLD)."""
import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import gateway

ROOT = Path(__file__).resolve().parent.parent


class QuietHandler(gateway.Handler):
    def log_message(self, *_args):
        pass


def _ago(seconds):
    return (datetime.now(timezone.utc).astimezone()
            - timedelta(seconds=seconds)).isoformat(timespec="seconds")


class UploadGuardTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gw-upload-guard-")
        tmp_path = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.data_dir = tmp_path / "data"
        self.data_dir.mkdir()
        self.db_path = self.data_dir / "gateway.db"
        self.tokens_path = self.data_dir / "tokens.json"
        self.tokens_path.write_text(json.dumps({
            "owner": "tok-owner", "coordinator": "tok-coord",
            "worker": "tok-worker", "stranger": "tok-stranger"}))
        patches = (
            patch.object(gateway, "DB_PATH", self.db_path),
            patch.object(gateway, "TOKENS_PATH", self.tokens_path),
            patch.object(gateway, "SESSION_SECRET_PATH", None),
            patch.object(gateway, "DEMO", False),
            patch.dict(os.environ, {"GW_OWNER_CIDRS": "", "GW_DATA_DIR": "",
                                    "GW_NOTIFY_CMD": "", "GW_NOTIFY_WEBHOOK": ""}),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        gateway.init_db()
        with gateway.db() as conn:
            for aid in ("worker", "stranger"):
                conn.execute(
                    "INSERT OR IGNORE INTO agents(id,name,role,department,"
                    "parent_id,icon,status,last_seen) VALUES(?,?,?,?,?,?,"
                    "'idle',?)",
                    (aid, aid.title(), "테스트", "QA", "coordinator", "🤖",
                     gateway.now_iso()))
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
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
        headers = {"User-Agent": "upload-guard-test/1.0"}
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
            with urlopen(req, timeout=15) as res:
                return res.status, res.headers, res.read()
        except HTTPError as res:
            with res:
                return res.code, res.headers, res.read()

    def _raw_post(self, path, payload, token="tok-owner"):
        req = Request(f"http://127.0.0.1:{self.port}{path}", method="POST",
                      data=payload, headers={
                          "Authorization": f"Bearer {token}",
                          "Content-Type": "application/octet-stream",
                          "User-Agent": "upload-guard-test/1.0"})
        try:
            with urlopen(req, timeout=15) as res:
                return res.status, res.read()
        except HTTPError as res:
            with res:
                return res.code, res.read()

    def _job(self, token="tok-owner", to_agent="coordinator"):
        status, _, raw = self._req("/jobs", method="POST", token=token, body={
            "to_agent": to_agent, "kind": "goal",
            "title": "guard test", "acceptance": "guarded"})
        self.assertEqual(status, 201, raw)
        return json.loads(raw)["job"]["id"]

    def _init(self, job, size=100, name="payload.bin", token="tok-owner"):
        return self._req(f"/jobs/{job}/uploads", method="POST", token=token,
                         body={"name": name, "title": name, "size": size})

    def _part_dir(self):
        return self.data_dir / "files" / ".partial"

    def _session_rows(self):
        with gateway.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM upload_sessions ORDER BY created_at")]

    # -- 1. permissions ----------------------------------------------------
    def test_job_write_permission_required_on_every_upload_path(self):
        job = self._job()  # from owner -> coordinator
        part_dir = self._part_dir()
        # single-request upload: unrelated agents are refused, no file saved
        for tok in ("tok-stranger", "tok-worker"):
            code, raw = self._raw_post(
                f"/jobs/{job}/files?name=intruder.bin", b"x" * 10, token=tok)
            self.assertEqual(code, 403, raw)
            err = json.loads(raw)
            self.assertIn("write permission", err["error"])
            self.assertEqual(err["job_id"], job)
        self.assertFalse((self.data_dir / "files" / str(job)
                          / "intruder.bin").exists())
        # chunk session init: unrelated agent refused
        for tok in ("tok-stranger", "tok-worker"):
            code, _, raw = self._init(job, token=tok)
            self.assertEqual(code, 403, raw)
        self.assertEqual(self._session_rows(), [])
        # init by a writer (owner) succeeds
        code, _, raw = self._init(job, size=50)
        self.assertEqual(code, 201, raw)
        uid = json.loads(raw)["upload_id"]
        part = part_dir / f"{uid}.part"
        self.assertTrue(part.exists())
        # every related path refuses unrelated agents and leaves the
        # session untouched
        for tok in ("tok-stranger", "tok-worker"):
            code, raw = self._raw_post(
                f"/jobs/{job}/uploads/{uid}?offset=0", b"a" * 10, token=tok)
            self.assertEqual(code, 403, raw)
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid}/complete", method="POST",
                token=tok, body={})
            self.assertEqual(code, 403, raw)
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid}/cancel", method="POST",
                token=tok, body={})
            self.assertEqual(code, 403, raw)
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid}", token=tok)
            self.assertEqual(code, 403, raw)
            code, _, raw = self._req(
                f"/jobs/{job}/uploads", token=tok)
            self.assertEqual(code, 403, raw)
        rows = self._session_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["received"], 0)
        self.assertTrue(part.exists())
        # the session creator (also job creator) can finish it
        code, raw = self._raw_post(
            f"/jobs/{job}/uploads/{uid}?offset=0", b"a" * 50)
        self.assertEqual(code, 200, raw)
        code, _, raw = self._req(
            f"/jobs/{job}/uploads/{uid}/complete", method="POST", body={})
        self.assertEqual(code, 201, raw)
        # the assignee (coordinator) has the same common job write right
        code, raw = self._raw_post(
            f"/jobs/{job}/files?name=assignee.bin", b"ok", token="tok-coord")
        self.assertEqual(code, 201, raw)
        code, _, raw = self._init(job, size=10, token="tok-coord")
        self.assertEqual(code, 201, raw)

    def test_other_writer_cannot_touch_or_query_someone_elses_session(self):
        job = self._job()  # owner (creator) -> coordinator (assignee)
        code, _, raw = self._init(job, size=100, token="tok-owner")
        self.assertEqual(code, 201, raw)
        uid = json.loads(raw)["upload_id"]
        part = self._part_dir() / f"{uid}.part"
        self.assertTrue(part.exists())
        # coordinator can write to the job, but the session belongs to owner
        for path, method, body in (
                (f"/jobs/{job}/uploads/{uid}?offset=0", "POST", b"x" * 10),
                (f"/jobs/{job}/uploads/{uid}/complete", "POST", {}),
                (f"/jobs/{job}/uploads/{uid}/cancel", "POST", {})):
            if isinstance(body, bytes):
                code, raw = self._raw_post(path, body, token="tok-coord")
            else:
                code, _, raw = self._req(path, method=method,
                                         token="tok-coord", body=body)
            self.assertEqual(code, 403, raw)
            self.assertIn("belongs to another agent",
                          json.loads(raw)["error"])
        # status query is refused too
        code, _, raw = self._req(f"/jobs/{job}/uploads/{uid}",
                                 token="tok-coord")
        self.assertEqual(code, 403, raw)
        self.assertIn("belongs to another agent", json.loads(raw)["error"])
        # nothing changed or was deleted
        rows = self._session_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["received"], 0)
        self.assertTrue(part.exists())
        # the session creator still sees and completes it
        code, _, raw = self._req(f"/jobs/{job}/uploads/{uid}")
        self.assertEqual(code, 200, raw)
        info = json.loads(raw)["upload"]
        self.assertEqual(info["received"], 0)
        self.assertEqual(info["complete"], False)
        self.assertIn("idle_expires_at", info)
        self.assertIn("absolute_expires_at", info)
        code, raw = self._raw_post(
            f"/jobs/{job}/uploads/{uid}?offset=0", b"y" * 100)
        self.assertEqual(code, 200, raw)
        code, _, raw = self._req(
            f"/jobs/{job}/uploads/{uid}/complete", method="POST", body={})
        self.assertEqual(code, 201, raw)
        # reverse: owner is not the creator of coordinator's session either
        code, _, raw = self._init(job, size=10, token="tok-coord")
        self.assertEqual(code, 201, raw)
        uid2 = json.loads(raw)["upload_id"]
        code, raw = self._raw_post(
            f"/jobs/{job}/uploads/{uid2}?offset=0", b"z" * 10, token="tok-owner")
        self.assertEqual(code, 403, raw)
        self.assertIn("belongs to another agent", json.loads(raw)["error"])

    # -- 2. concurrency / budget ------------------------------------------
    def test_session_count_limits_server_and_per_agent(self):
        job = self._job()
        with patch.object(gateway, "UPLOAD_MAX_SESSIONS_PER_AGENT", 1), \
                patch.object(gateway, "UPLOAD_MAX_SESSIONS", 2), \
                patch.object(gateway, "UPLOAD_MAX_ACTIVE_BYTES", 10_000), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0):
            code, _, raw = self._init(job, size=100, token="tok-owner")
            self.assertEqual(code, 201, raw)
            uid_owner = json.loads(raw)["upload_id"]
            # same agent's second active session -> 429 (agent scope)
            code, _, raw = self._init(job, size=100, token="tok-owner")
            self.assertEqual(code, 429, raw)
            err = json.loads(raw)
            self.assertEqual(err["scope"], "agent")
            self.assertEqual(err["limit"], 1)
            # another writer may still hold one session
            code, _, raw = self._init(job, size=100, token="tok-coord")
            self.assertEqual(code, 201, raw)
            # third session server-wide -> 429 (server scope)
            code, _, raw = self._init(job, size=100, token="tok-coord")
            self.assertEqual(code, 429, raw)
            err = json.loads(raw)
            self.assertEqual(err["scope"], "server")
            self.assertEqual(err["limit"], 2)
            # cancel releases the slot immediately
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid_owner}/cancel", method="POST",
                body={})
            self.assertEqual(code, 200, raw)
            code, _, raw = self._init(job, size=100, token="tok-owner")
            self.assertEqual(code, 201, raw)
        self.assertEqual(len(list(self._part_dir().glob("*.part"))), 2)

    def test_active_reserved_bytes_budget_and_release(self):
        job = self._job()
        with patch.object(gateway, "UPLOAD_MAX_ACTIVE_BYTES", 1000), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0), \
                patch.object(gateway, "_free_disk_bytes",
                             return_value=10 ** 12):
            code, _, raw = self._init(job, size=600)
            self.assertEqual(code, 201, raw)
            uid1 = json.loads(raw)["upload_id"]
            # 600 + 401 > 1000 -> 507 with explicit numbers
            code, _, raw = self._init(job, size=401)
            self.assertEqual(code, 507, raw)
            err = json.loads(raw)
            self.assertEqual(err["budget_bytes"], 1000)
            self.assertEqual(err["reserved_bytes"], 600)
            self.assertEqual(err["requested_bytes"], 401)
            # single-request upload also draws from the same budget
            code, raw = self._raw_post(
                f"/jobs/{job}/files?name=over.bin", b"x" * 401)
            self.assertEqual(code, 507, raw)
            self.assertIn("budget", json.loads(raw)["error"])
            # exactly fills the remaining budget
            code, _, raw = self._init(job, size=400)
            self.assertEqual(code, 201, raw)
            uid2 = json.loads(raw)["upload_id"]
            code, _, raw = self._init(job, size=1)
            self.assertEqual(code, 507, raw)
            # cancel frees the reservation right away
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid1}/cancel", method="POST", body={})
            self.assertEqual(code, 200, raw)
            code, _, raw = self._init(job, size=600)
            self.assertEqual(code, 201, raw)
            uid3 = json.loads(raw)["upload_id"]
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid2}/cancel", method="POST", body={})
            self.assertEqual(code, 200, raw)
            # single upload that fits the freed budget succeeds
            code, raw = self._raw_post(
                f"/jobs/{job}/files?name=fits.bin", b"x" * 400)
            self.assertEqual(code, 201, raw)
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid3}/cancel", method="POST", body={})
            self.assertEqual(code, 200, raw)
        self.assertEqual(self._session_rows(), [])
        self.assertEqual(list(self._part_dir().glob("*.part")), [])

    def test_concurrent_chunk_write_limit_returns_429(self):
        job = self._job()
        with patch.object(gateway, "UPLOAD_MAX_CONCURRENT_WRITES", 1), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0):
            code, _, raw = self._init(job, size=100)
            self.assertEqual(code, 201, raw)
            uid = json.loads(raw)["upload_id"]
            self.assertTrue(gateway._upload_write_slot_acquire())
            try:
                code, raw = self._raw_post(
                    f"/jobs/{job}/uploads/{uid}?offset=0", b"a" * 10)
                self.assertEqual(code, 429, raw)
                err = json.loads(raw)
                self.assertEqual(err["limit"], 1)
                self.assertIn("concurrent", err["error"])
                self.assertEqual(self._session_rows()[0]["received"], 0)
                # single-request upload also waits for a slot
                code, raw = self._raw_post(
                    f"/jobs/{job}/files?name=busy.bin", b"abc")
                self.assertEqual(code, 429, raw)
            finally:
                gateway._upload_write_slot_release()
            code, raw = self._raw_post(
                f"/jobs/{job}/uploads/{uid}?offset=0", b"a" * 100)
            self.assertEqual(code, 200, raw)

    # -- 3. expiry + sweeper ----------------------------------------------
    def test_idle_and_absolute_expiry_purge_part_and_release(self):
        job = self._job()
        with patch.object(gateway, "UPLOAD_SESSION_IDLE_TTL", 100), \
                patch.object(gateway, "UPLOAD_SESSION_TTL", 1000), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0):
            # idle timeout: last chunk long ago, created recently
            code, _, raw = self._init(job, size=100)
            uid_idle = json.loads(raw)["upload_id"]
            with gateway.db() as conn:
                conn.execute(
                    "UPDATE upload_sessions SET created_at=?, updated_at=?"
                    " WHERE upload_id=?",
                    (_ago(300), _ago(200), uid_idle))
            part = self._part_dir() / f"{uid_idle}.part"
            self.assertTrue(part.exists())
            code, raw = self._raw_post(
                f"/jobs/{job}/uploads/{uid_idle}?offset=0", b"x" * 10)
            self.assertEqual(code, 404, raw)
            self.assertEqual(json.loads(raw)["reason"], "idle_timeout")
            self.assertFalse(part.exists())
            self.assertEqual(self._session_rows(), [])

            # absolute max age: recently active but created too long ago
            code, _, raw = self._init(job, size=100)
            uid_age = json.loads(raw)["upload_id"]
            with gateway.db() as conn:
                conn.execute(
                    "UPDATE upload_sessions SET created_at=?, updated_at=?"
                    " WHERE upload_id=?",
                    (_ago(2000), _ago(5), uid_age))
            part_age = self._part_dir() / f"{uid_age}.part"
            code, _, raw = self._req(f"/jobs/{job}/uploads/{uid_age}")
            self.assertEqual(code, 404, raw)
            self.assertEqual(json.loads(raw)["reason"], "max_age")
            self.assertFalse(part_age.exists())
            self.assertEqual(self._session_rows(), [])

            # fresh enough session is still usable
            code, _, raw = self._init(job, size=100)
            uid_ok = json.loads(raw)["upload_id"]
            with gateway.db() as conn:
                conn.execute(
                    "UPDATE upload_sessions SET created_at=?, updated_at=?"
                    " WHERE upload_id=?",
                    (_ago(200), _ago(50), uid_ok))
            code, raw = self._raw_post(
                f"/jobs/{job}/uploads/{uid_ok}?offset=0", b"z" * 100)
            self.assertEqual(code, 200, raw)

    def test_background_cleanup_thread_runs_independently_and_stops(self):
        job = self._job()
        code, _, raw = self._init(job, size=100)
        self.assertEqual(code, 201, raw)
        uid = json.loads(raw)["upload_id"]
        part = self._part_dir() / f"{uid}.part"
        with gateway.db() as conn:
            conn.execute(
                "UPDATE upload_sessions SET created_at=?, updated_at=?"
                " WHERE upload_id=?",
                (_ago(7200), _ago(7200), uid))
        self.assertTrue(part.exists())
        thread = gateway.start_upload_cleanup_thread(interval=0.05)
        try:
            deadline = time.time() + 3
            while time.time() < deadline:
                if not self._session_rows() and not part.exists():
                    break
                time.sleep(0.05)
            self.assertEqual(self._session_rows(), [],
                             "sweeper must clean without any upload request")
            self.assertFalse(part.exists())
            # idempotent start returns the same running thread
            self.assertIs(gateway.start_upload_cleanup_thread(interval=0.05),
                          thread)
        finally:
            stopped = gateway.stop_upload_cleanup_thread()
        self.assertTrue(stopped)
        self.assertFalse(thread.is_alive())
        # stopping again is a harmless no-op
        self.assertFalse(gateway.stop_upload_cleanup_thread())

    def test_cancel_deletes_session_and_part_immediately(self):
        job = self._job()
        with patch.object(gateway, "UPLOAD_CHUNK_BYTES", 10), \
                patch.object(gateway, "UPLOAD_MAX_ACTIVE_BYTES", 1000), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0), \
                patch.object(gateway, "_free_disk_bytes",
                             return_value=10 ** 12):
            code, _, raw = self._init(job, size=1000)
            self.assertEqual(code, 201, raw)
            uid = json.loads(raw)["upload_id"]
            code, raw = self._raw_post(
                f"/jobs/{job}/uploads/{uid}?offset=0", b"a" * 10)
            self.assertEqual(code, 200, raw)
            part = self._part_dir() / f"{uid}.part"
            self.assertTrue(part.exists())
            self.assertGreater(part.stat().st_size, 0)
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid}/cancel", method="POST", body={})
            self.assertEqual(code, 200, raw)
            self.assertFalse(part.exists())
            self.assertEqual(self._session_rows(), [])
            # budget is free again -> a full-size session fits
            code, _, raw = self._init(job, size=1000)
            self.assertEqual(code, 201, raw)
            # cancelling the already-cancelled session -> 404
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid}/cancel", method="POST", body={})
            self.assertEqual(code, 404, raw)

    # -- 3b. transfer deadline during the socket read (#797) -------------
    def _open_slow_upload(self, path, total, send_first=b"",
                          token="tok-owner"):
        """Raw socket POST whose body is only partly sent (or stalled)."""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        head = (
            f"POST {path} HTTP/1.0\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {token}\r\n"
            f"Content-Type: application/octet-stream\r\n"
            f"Content-Length: {total}\r\n\r\n").encode()
        s.sendall(head + send_first)
        return s

    def _read_response(self, s, timeout=10):
        s.settimeout(timeout)
        buf = b""
        while True:
            try:
                part = s.recv(65536)
            except socket.timeout:
                break
            if not part:
                break
            buf += part
            if b"\r\n\r\n" in buf:
                head, _, body = buf.partition(b"\r\n\r\n")
                m = re.search(rb"Content-Length: (\d+)", head, re.I)
                if m and len(body) >= int(m.group(1)):
                    break
        head, _, body = buf.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        return status, json.loads(body) if body else None

    def test_single_upload_request_deadline_stops_blocked_client_and_releases(self):
        job = self._job()
        with patch.object(gateway, "UPLOAD_REQUEST_TIMEOUT", 0.4), \
                patch.object(gateway, "UPLOAD_SOCKET_READ_TIMEOUT", 10), \
                patch.object(gateway, "UPLOAD_MAX_CONCURRENT_WRITES", 1), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0):
            started = time.monotonic()
            s = self._open_slow_upload(
                f"/jobs/{job}/files?name=blocked.bin", 1000, b"x" * 10)
            try:
                status, err = self._read_response(s)
            finally:
                s.close()
            elapsed = time.monotonic() - started
            self.assertEqual(status, 408, err)
            self.assertEqual(err["reason"], "request_timeout")
            self.assertEqual(err["size"], 1000)
            self.assertLess(elapsed, 3.0)
            # write slot, single-upload budget and .part all released
            self.assertEqual(gateway._active_upload_writes, 0)
            self.assertEqual(gateway._single_upload_bytes(), 0)
            self.assertEqual(list(self._part_dir().glob("*.part")), [])
            self.assertFalse((self.data_dir / "files" / str(job)
                              / "blocked.bin").exists())
            # the next upload succeeds immediately (slot 1 of 1 free)
            code, raw = self._raw_post(
                f"/jobs/{job}/files?name=after.bin", b"ok")
            self.assertEqual(code, 201, raw)

    def test_single_upload_slow_trickle_stops_at_request_deadline(self):
        job = self._job()
        stop = threading.Event()
        with patch.object(gateway, "UPLOAD_REQUEST_TIMEOUT", 0.6), \
                patch.object(gateway, "UPLOAD_SOCKET_READ_TIMEOUT", 10), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0):
            s = self._open_slow_upload(
                f"/jobs/{job}/files?name=trickle.bin", 1000, b"a")
            def trickle():
                try:
                    while not stop.is_set():
                        s.sendall(b"b")
                        time.sleep(0.03)
                except OSError:
                    pass
            t = threading.Thread(target=trickle, daemon=True)
            t.start()
            try:
                started = time.monotonic()
                status, err = self._read_response(s)
                elapsed = time.monotonic() - started
            finally:
                stop.set()
                t.join(2)
                s.close()
            self.assertEqual(status, 408, err)
            self.assertEqual(err["reason"], "request_timeout")
            # bytes kept arriving (~33 B/s), so only the deadline could stop
            # the read well before the 1000-byte body was complete
            self.assertLess(elapsed, 3.0)
            self.assertEqual(gateway._active_upload_writes, 0)
            self.assertEqual(gateway._single_upload_bytes(), 0)
            self.assertEqual(list(self._part_dir().glob("*.part")), [])

    def test_single_upload_socket_idle_timeout_releases_resources(self):
        job = self._job()
        with patch.object(gateway, "UPLOAD_REQUEST_TIMEOUT", 30), \
                patch.object(gateway, "UPLOAD_SOCKET_READ_TIMEOUT", 0.3), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0):
            started = time.monotonic()
            s = self._open_slow_upload(
                f"/jobs/{job}/files?name=idle.bin", 1000, b"xx")
            try:
                status, err = self._read_response(s)
            finally:
                s.close()
            elapsed = time.monotonic() - started
            self.assertEqual(status, 408, err)
            self.assertEqual(err["reason"], "socket_idle_timeout")
            self.assertLess(elapsed, 3.0)
            self.assertEqual(gateway._active_upload_writes, 0)
            self.assertEqual(gateway._single_upload_bytes(), 0)
            self.assertEqual(list(self._part_dir().glob("*.part")), [])

    def test_chunk_session_absolute_expiry_during_transfer_frees_all_resources(self):
        job = self._job()
        with patch.object(gateway, "UPLOAD_CHUNK_BYTES", 100), \
                patch.object(gateway, "UPLOAD_MAX_ACTIVE_BYTES", 100), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0), \
                patch.object(gateway, "_free_disk_bytes",
                             return_value=10 ** 12), \
                patch.object(gateway, "UPLOAD_SESSION_TTL", 10.0), \
                patch.object(gateway, "UPLOAD_SESSION_IDLE_TTL", 1000), \
                patch.object(gateway, "UPLOAD_REQUEST_TIMEOUT", 60), \
                patch.object(gateway, "UPLOAD_SOCKET_READ_TIMEOUT", 30), \
                patch.object(gateway, "UPLOAD_MAX_CONCURRENT_WRITES", 1):
            code, _, raw = self._init(job, size=100, name="expiring.bin")
            self.assertEqual(code, 201, raw)
            uid = json.loads(raw)["upload_id"]
            part = self._part_dir() / f"{uid}.part"
            self.assertTrue(part.exists())
            # created ~9.5s ago against a 10s absolute TTL: it expires
            # ~0.5s into the stalled chunk read
            created = (datetime.now(timezone.utc) - timedelta(seconds=9.5)
                       ).isoformat()
            with gateway.db() as conn:
                conn.execute(
                    "UPDATE upload_sessions SET created_at=?, updated_at=? "
                    "WHERE upload_id=?", (created, _ago(0), uid))
            s = self._open_slow_upload(
                f"/jobs/{job}/uploads/{uid}?offset=0", 100, b"x" * 10)
            try:
                started = time.monotonic()
                status, err = self._read_response(s)
                elapsed = time.monotonic() - started
            finally:
                s.close()
            self.assertEqual(status, 410, err)
            self.assertEqual(err["reason"], "max_age")
            self.assertTrue(err.get("session_cleaned"))
            self.assertLess(elapsed, 5.0)
            # session row (reserved bytes), .part, lock and write slot freed
            self.assertEqual(self._session_rows(), [])
            self.assertFalse(part.exists())
            stats = gateway._upload_active_stats()
            self.assertEqual(stats["count"], 0)
            self.assertEqual(stats["reserved_bytes"], 0)
            self.assertEqual(gateway._active_upload_writes, 0)
            with gateway._upload_locks_guard:
                self.assertNotIn(uid, gateway._upload_locks)
            # budget is exactly 100 bytes: success now proves nothing leaked
            code, _, raw = self._init(job, size=100, name="next.bin")
            self.assertEqual(code, 201, raw)
            uid2 = json.loads(raw)["upload_id"]
            code, raw = self._raw_post(
                f"/jobs/{job}/uploads/{uid2}?offset=0", b"y" * 100)
            self.assertEqual(code, 200, raw)
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid2}/complete", method="POST", body={})
            self.assertEqual(code, 201, raw)

    def test_chunk_request_deadline_returns_408_keeps_session_for_retry(self):
        job = self._job()
        with patch.object(gateway, "UPLOAD_CHUNK_BYTES", 100), \
                patch.object(gateway, "UPLOAD_SESSION_TTL", 1000.0), \
                patch.object(gateway, "UPLOAD_SESSION_IDLE_TTL", 1000.0), \
                patch.object(gateway, "UPLOAD_REQUEST_TIMEOUT", 0.4), \
                patch.object(gateway, "UPLOAD_SOCKET_READ_TIMEOUT", 10), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0), \
                patch.object(gateway, "UPLOAD_MAX_CONCURRENT_WRITES", 1):
            code, _, raw = self._init(job, size=100, name="retry.bin")
            self.assertEqual(code, 201, raw)
            uid = json.loads(raw)["upload_id"]
            part = self._part_dir() / f"{uid}.part"
            s = self._open_slow_upload(
                f"/jobs/{job}/uploads/{uid}?offset=0", 100, b"x" * 10)
            try:
                started = time.monotonic()
                status, err = self._read_response(s)
                elapsed = time.monotonic() - started
            finally:
                s.close()
            self.assertEqual(status, 408, err)
            self.assertEqual(err["reason"], "request_timeout")
            self.assertTrue(err["retryable"])
            self.assertEqual(err["received"], 0)
            self.assertLess(elapsed, 3.0)
            # session kept; the 10 partial bytes were truncated back to 0
            rows = self._session_rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["received"], 0)
            self.assertEqual(part.stat().st_size, 0)
            self.assertEqual(gateway._active_upload_writes, 0)
            # retrying the same chunk works immediately (slot 1 of 1 free)
            code, raw = self._raw_post(
                f"/jobs/{job}/uploads/{uid}?offset=0", b"z" * 100)
            self.assertEqual(code, 200, raw)
            self.assertEqual(json.loads(raw)["received"], 100)
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid}/complete", method="POST", body={})
            self.assertEqual(code, 201, raw)

    def test_cloudflare_timeout_guidance_and_volume_evidence_are_documented(self):
        api = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
        self.assertNotIn("100초", api)
        for needle in ("125초", "30초", "Proxy Read Timeout",
                       "Proxy Write Timeout", "proxy_read_timeout",
                       "connectTimeout", "tlsTimeout", "keepAliveTimeout",
                       "cloudflared", "조정 불가", "89G", "825M", "95%",
                       "/dev/nvme0n1p2", "#776", "UPLOAD_REQUEST_TIMEOUT",
                       "UPLOAD_SOCKET_READ_TIMEOUT", "410", "408"):
            self.assertIn(needle, api, f"API.md missing {needle!r}")
        src = (ROOT / "gateway.py").read_text(encoding="utf-8")
        for needle in ("UPLOAD_REQUEST_TIMEOUT = _upload_env_seconds",
                       "UPLOAD_SOCKET_READ_TIMEOUT = _upload_env_seconds",
                       "sock.settimeout(", "self.rfile.read1(",
                       "time.monotonic()"):
            self.assertIn(needle, src, f"gateway.py missing {needle!r}")

    # -- 4. docs / prompt / client separation -----------------------------
    def test_path_guidance_is_separated_and_mcp_cli_status_is_documented(self):
        api = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
        for needle in ("공개 경로", "직접 경로", "Cloudflare", "100MB",
                       "mcp_server.py", "gwctl.py", "MCP", "CLI", "429",
                       "507", "유휴", "절대", "df -h",
                       "Maximum Upload Size", "세션 소유자"):
            self.assertIn(needle, api, f"API.md missing {needle!r}")
        self.assertNotIn("최대 50MB", api)

        prompt = (ROOT / "prompts" / "first-agent.md").read_text(encoding="utf-8")
        for needle in ("500MB", "공개 경로", "직접 경로", "/uploads",
                       "MCP", "gwctl", "청크", "403"):
            self.assertIn(needle, prompt, f"first-agent missing {needle!r}")

        html = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        prompt_js = html[html.index("function connectPrompt"):
                         html.index("async function copyText")]
        for needle in ("공개 경로", "직접 경로", "/uploads", "MCP", "gwctl",
                       "청크", "403"):
            self.assertIn(needle, prompt_js,
                          f"connectPrompt missing {needle!r}")
        self.assertIn("자동", html)
        self.assertIn("50MB씩 나눠", html)

        # MCP / CLI really have no upload capability (REST only)
        mcp = (ROOT / "mcp_server.py").read_text(encoding="utf-8")
        self.assertNotIn("/files", mcp)
        self.assertNotIn("uploads", mcp)
        self.assertNotIn("upload_file", mcp)
        gwctl = (ROOT / "gwctl.py").read_text(encoding="utf-8")
        self.assertNotIn("/files", gwctl)
        self.assertNotIn("uploads", gwctl)
        self.assertNotIn("upload", gwctl.lower())


if __name__ == "__main__":
    unittest.main()
