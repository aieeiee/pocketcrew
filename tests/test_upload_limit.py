"""Upload-limit tests for #774/#779: 50 MB -> 500 MB, decimal MB unit,
streamed single-request uploads, and the <=50 MB chunked upload path that
stays under Cloudflare's 100 MB per-request body cap (Free/Pro)."""
import http.client
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import gateway

ROOT = Path(__file__).resolve().parent.parent
MB = 1_000_000


def _big_tmp_parent():
    """A temp parent with room for the 500 MB boundary test.

    GitHub runners have plenty of room in /tmp; this sandbox's /tmp is a
    128 MB tmpfs, so fall back to a folder beside the repo (cleaned up)."""
    t = tempfile.gettempdir()
    try:
        if shutil.disk_usage(t).free >= 2 * 1024 * 1024 * 1024:
            return None
    except OSError:
        pass
    fallback = ROOT / ".upload-test-tmp"
    fallback.mkdir(exist_ok=True)
    return str(fallback)


class QuietHandler(gateway.Handler):
    def log_message(self, *_args):
        pass


class UploadLimitTest(unittest.TestCase):
    def setUp(self):
        self._tmp_parent = _big_tmp_parent()
        self.temp = tempfile.TemporaryDirectory(
            prefix="gw-upload-test-", dir=self._tmp_parent)
        tmp_path = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        if self._tmp_parent:
            self.addCleanup(lambda: shutil.rmtree(self._tmp_parent,
                                                  ignore_errors=True))
        self.data_dir = tmp_path / "data"
        self.data_dir.mkdir()
        self.db_path = self.data_dir / "gateway.db"
        self.tokens_path = self.data_dir / "tokens.json"
        self.tokens_path.write_text(json.dumps({"owner": "tok-owner",
                                                "coordinator": "tok-coord"}))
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
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port

    # -- helpers -----------------------------------------------------------
    def _req(self, path, method="GET", body=None, token="tok-owner",
             content_type="application/json"):
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {"User-Agent": "upload-test/1.0"}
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
            with urlopen(req, timeout=30) as res:
                return res.status, res.headers, res.read()
        except HTTPError as res:
            with res:
                return res.code, res.headers, res.read()

    def _job(self):
        status, _, raw = self._req("/jobs", method="POST", body={
            "to_agent": "coordinator", "kind": "goal",
            "title": "upload test", "acceptance": "file stored"})
        self.assertEqual(status, 201, raw)
        return json.loads(raw)["job"]["id"]

    def _raw_post(self, path, payload, token="tok-owner"):
        req = Request(f"http://127.0.0.1:{self.port}{path}", method="POST",
                      data=payload, headers={
                          "Authorization": f"Bearer {token}",
                          "Content-Type": "application/octet-stream",
                          "User-Agent": "upload-test/1.0"})
        try:
            with urlopen(req, timeout=30) as res:
                return res.status, res.read()
        except HTTPError as res:
            with res:
                return res.code, res.read()

    # -- constants and unit ------------------------------------------------
    def test_limit_is_decimal_500mb_and_chunks_stay_under_cloudflare_cap(self):
        self.assertEqual(gateway.MB, 1_000_000)
        self.assertEqual(gateway.MAX_UPLOAD_BYTES, 500 * 1_000_000)  # 500 MB
        self.assertEqual(gateway.UPLOAD_CHUNK_BYTES, 50 * 1_000_000)  # 50 MB
        self.assertLess(gateway.UPLOAD_CHUNK_BYTES, 100 * 1_000_000)
        self.assertLess(gateway.UPLOAD_CHUNK_BYTES, gateway.MAX_UPLOAD_BYTES)
        self.assertEqual(gateway.UPLOAD_DISK_RESERVE_BYTES, 1_000 * MB)
        src = (ROOT / "gateway.py").read_text(encoding="utf-8")
        self.assertIn("MAX_UPLOAD_BYTES = 500 * MB", src)

    # -- single-request path (small patched limit for fast boundaries) ----
    def test_single_upload_boundary_at_limit_and_over_limit(self):
        job = self._job()
        with patch.object(gateway, "MAX_UPLOAD_BYTES", 4096):
            code, raw = self._raw_post(
                f"/jobs/{job}/files?name=exact.bin", b"x" * 4096)
            self.assertEqual(code, 201, raw)
            uid = json.loads(raw)["update_id"]
            saved = self.data_dir / "files" / str(job) / "exact.bin"
            self.assertEqual(saved.stat().st_size, 4096)

            code, raw = self._raw_post(
                f"/jobs/{job}/files?name=over.bin", b"x" * 4097)
            self.assertEqual(code, 413, raw)
            err = json.loads(raw)
            self.assertEqual(err["max_bytes"], 4096)
            self.assertIn("4,096", err["error"])
            self.assertFalse(
                (self.data_dir / "files" / str(job) / "over.bin").exists())

            code, raw = self._raw_post(f"/jobs/{job}/files?name=empty.bin", b"")
            self.assertEqual(code, 400, raw)

            # download still returns the exact bytes
            code, _, data = self._req(f"/files/{uid}")
            self.assertEqual(code, 200)
            self.assertEqual(data, b"x" * 4096)

    def test_single_upload_rejected_when_disk_space_is_low(self):
        job = self._job()
        with patch.object(gateway, "_free_disk_bytes", return_value=0):
            code, raw = self._raw_post(
                f"/jobs/{job}/files?name=nospace.bin", b"data")
            self.assertEqual(code, 507, raw)
            self.assertFalse(
                (self.data_dir / "files" / str(job) / "nospace.bin").exists())

    # -- real 500 MB boundary on a local server ----------------------------
    def test_real_500mb_single_upload_and_one_byte_over(self):
        job = self._job()
        total = 500 * MB
        block = (b"0123456789abcdef" * (1024 * 1024 // 16))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
        try:
            conn.putrequest("POST",
                            f"/jobs/{job}/files?name=big500.bin&title=big500")
            conn.putheader("Authorization", "Bearer tok-owner")
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Content-Length", str(total))
            conn.endheaders()
            sent = 0
            while sent < total:
                chunk = block if total - sent >= len(block) else block[:total - sent]
                conn.send(chunk)
                sent += len(chunk)
            res = conn.getresponse()
            raw = res.read()
            self.assertEqual(res.status, 201, raw[:300])
            info = json.loads(raw)
            self.assertEqual(info["file_name"], "big500.bin")
            saved = self.data_dir / "files" / str(job) / "big500.bin"
            self.assertEqual(saved.stat().st_size, total)
            partial = self.data_dir / "files" / ".partial"
            self.assertEqual(list(partial.glob("*.part")), [])
        finally:
            conn.close()
        # 500,000,001 bytes must be refused with 413 before the body is read
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            s.sendall(
                (f"POST /jobs/{job}/files?name=over500.bin HTTP/1.0\r\n"
                 f"Host: 127.0.0.1\r\nAuthorization: Bearer tok-owner\r\n"
                 f"Content-Length: {total + 1}\r\n\r\n").encode())
            buf = b""
            while True:
                part = s.recv(65536)
                if not part:
                    break
                buf += part
            head, _, body = buf.partition(b"\r\n\r\n")
            self.assertIn(b" 413 ", head.split(b"\r\n")[0] + b" ", head)
            err = json.loads(body)
            self.assertEqual(err["max_bytes"], total)
            self.assertEqual(err["size"], total + 1)
            self.assertIn("500MB", err["error"])
        finally:
            s.close()
        self.assertFalse(
            (self.data_dir / "files" / str(job) / "over500.bin").exists())
        # free the 500 MB file right away
        (self.data_dir / "files" / str(job) / "big500.bin").unlink()

    def test_oversize_with_expect_100_is_rejected_before_continue(self):
        job = self._job()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            s.sendall(
                (f"POST /jobs/{job}/files?name=big.bin HTTP/1.1\r\n"
                 f"Host: 127.0.0.1\r\nAuthorization: Bearer tok-owner\r\n"
                 f"Expect: 100-continue\r\n"
                 f"Content-Length: {gateway.MAX_UPLOAD_BYTES + 1}\r\n\r\n").encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                part = s.recv(65536)
                if not part:
                    break
                buf += part
            head, _, rest = buf.partition(b"\r\n\r\n")
            self.assertIn(b" 413 ", head.split(b"\r\n")[0] + b" ", head)
            self.assertNotIn(b"100 Continue", head)
            while b"}" not in rest:
                part = s.recv(65536)
                if not part:
                    break
                rest += part
            err = json.loads(rest)
            self.assertEqual(err["max_bytes"], gateway.MAX_UPLOAD_BYTES)
            self.assertIn("500MB", err["error"])
        finally:
            s.close()

    # -- chunked upload path (Cloudflare-safe requests) --------------------
    def test_chunked_upload_flow_and_error_cases(self):
        job = self._job()
        payload = bytes(range(256)) * 12  # 3072 bytes
        with patch.object(gateway, "UPLOAD_CHUNK_BYTES", 1024), \
                patch.object(gateway, "MAX_UPLOAD_BYTES", 4096), \
                patch.object(gateway, "UPLOAD_DISK_RESERVE_BYTES", 0):
            # over the total limit -> 413
            code, _, raw = self._req(f"/jobs/{job}/uploads", method="POST", body={
                "name": "too-big.bin", "size": 4097})
            self.assertEqual(code, 413, raw)
            self.assertEqual(json.loads(raw)["max_bytes"], 4096)

            code, _, raw = self._req(f"/jobs/{job}/uploads", method="POST",
                                     body={"name": "x.bin", "size": 0})
            self.assertEqual(code, 400, raw)

            code, _, raw = self._req(f"/jobs/{job}/uploads", method="POST", body={
                "name": "payload.bin", "title": "chunked", "size": len(payload)})
            self.assertEqual(code, 201, raw)
            sess = json.loads(raw)
            self.assertEqual(sess["chunk_size"], 1024)
            self.assertEqual(sess["max_bytes"], 4096)
            self.assertEqual(sess["received"], 0)
            uid = sess["upload_id"]

            base = f"/jobs/{job}/uploads/{uid}"
            # first chunk
            code, raw = self._raw_post(f"{base}?offset=0", payload[:1024])
            self.assertEqual(code, 200, raw)
            self.assertEqual(json.loads(raw)["received"], 1024)
            # wrong offset -> 409 with expected offset
            code, raw = self._raw_post(f"{base}?offset=512", payload[1024:2048])
            self.assertEqual(code, 409, raw)
            self.assertEqual(json.loads(raw)["expected_offset"], 1024)
            # chunk bigger than the per-request limit -> 413
            code, raw = self._raw_post(f"{base}?offset=1024", b"z" * 1025)
            self.assertEqual(code, 413, raw)
            self.assertEqual(json.loads(raw)["chunk_size"], 1024)
            # completing early -> 409 incomplete
            code, _, raw = self._req(f"{base}/complete", method="POST", body={})
            self.assertEqual(code, 409, raw)
            self.assertEqual(json.loads(raw)["received"], 1024)
            # remaining chunks (offset omitted on the last one uses received)
            code, raw = self._raw_post(f"{base}?offset=1024", payload[1024:2048])
            self.assertEqual(code, 200, raw)
            code, raw = self._raw_post(f"{base}?offset=2048", payload[2048:])
            self.assertEqual(code, 200, raw)
            self.assertTrue(json.loads(raw)["complete"])
            # no partial files left before/after complete
            code, _, raw = self._req(f"{base}/complete", method="POST", body={})
            self.assertEqual(code, 201, raw)
            info = json.loads(raw)
            self.assertEqual(info["file_name"], "payload.bin")
            part_dir = self.data_dir / "files" / ".partial"
            self.assertEqual(list(part_dir.glob("*.part")), [])
            code, _, data = self._req(info["download"])
            self.assertEqual(code, 200)
            self.assertEqual(data, payload)
            # session is gone after complete
            code, raw = self._raw_post(f"{base}?offset=3072", b"")
            self.assertIn(code, (400, 404))

            # cancel removes the session and its partial file
            code, _, raw = self._req(f"/jobs/{job}/uploads", method="POST",
                                     body={"name": "cancel.bin", "size": 2048})
            uid2 = json.loads(raw)["upload_id"]
            code, raw = self._raw_post(
                f"/jobs/{job}/uploads/{uid2}?offset=0", b"a" * 1024)
            self.assertEqual(code, 200)
            self.assertTrue((part_dir / f"{uid2}.part").exists())
            code, _, raw = self._req(
                f"/jobs/{job}/uploads/{uid2}/cancel", method="POST", body={})
            self.assertEqual(code, 200, raw)
            self.assertFalse((part_dir / f"{uid2}.part").exists())
            code, raw = self._raw_post(
                f"/jobs/{job}/uploads/{uid2}?offset=1024", b"a" * 1024)
            self.assertEqual(code, 404, raw)

            # chunk that would exceed the declared size -> 413
            code, _, raw = self._req(f"/jobs/{job}/uploads", method="POST",
                                     body={"name": "small.bin", "size": 100})
            uid3 = json.loads(raw)["upload_id"]
            code, raw = self._raw_post(
                f"/jobs/{job}/uploads/{uid3}?offset=0", b"b" * 200)
            self.assertEqual(code, 413, raw)

    def test_chunked_init_rejected_when_disk_space_is_low(self):
        job = self._job()
        with patch.object(gateway, "_free_disk_bytes", return_value=0):
            code, _, raw = self._req(f"/jobs/{job}/uploads", method="POST",
                                     body={"name": "a.bin", "size": 100})
            self.assertEqual(code, 507, raw)

    def test_stale_upload_sessions_are_cleaned_up(self):
        job = self._job()
        code, _, raw = self._req(f"/jobs/{job}/uploads", method="POST",
                                 body={"name": "stale.bin", "size": 100})
        self.assertEqual(code, 201, raw)
        stale_id = json.loads(raw)["upload_id"]
        part = self.data_dir / "files" / ".partial" / f"{stale_id}.part"
        self.assertTrue(part.exists())
        with gateway.db() as conn:
            conn.execute("UPDATE upload_sessions SET updated_at=? "
                         "WHERE upload_id=?",
                         ("2020-01-01T00:00:00+09:00", stale_id))
        # a new init opportunistically drops the expired session
        code, _, raw = self._req(f"/jobs/{job}/uploads", method="POST",
                                 body={"name": "fresh.bin", "size": 100})
        self.assertEqual(code, 201, raw)
        self.assertFalse(part.exists())
        code, raw = self._raw_post(
            f"/jobs/{job}/uploads/{stale_id}?offset=0", b"x" * 10)
        self.assertEqual(code, 404, raw)

    # -- UI / docs consistency ---------------------------------------------
    def test_dashboard_docs_and_prompt_use_the_same_500mb_rule(self):
        html = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("MAX_UPLOAD_BYTES=500*1000*1000", html)
        self.assertIn("UPLOAD_CHUNK_BYTES=50*1000*1000", html)
        self.assertIn("/jobs/${id}/uploads", html)
        self.assertIn("파일당 최대 500MB", html)
        self.assertIn("50MB씩 나눠", html)
        api = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
        self.assertIn("500,000,000", api)
        self.assertIn("50,000,000", api)
        self.assertNotIn("최대 50MB", api)
        prompt = (ROOT / "prompts" / "first-agent.md").read_text(encoding="utf-8")
        self.assertIn("500MB", prompt)
        # MCP exposes no upload tool (agents upload over REST); make that explicit
        mcp = (ROOT / "mcp_server.py").read_text(encoding="utf-8")
        self.assertNotIn("/files", mcp)
        self.assertNotIn("uploads", mcp)


if __name__ == "__main__":
    unittest.main()
