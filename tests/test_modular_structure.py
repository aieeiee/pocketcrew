"""Regression tests for modularized pocketcrew package and static assets."""
import http.client
import io
import json
import os
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

import gateway
from pocketcrew import dedupe, demo, exports, graph, insights

ROOT = Path(__file__).resolve().parent.parent


class QuietHandler(gateway.Handler):
    def log_message(self, *_args):
        pass


class ModularStructureUnitTest(unittest.TestCase):
    def test_pocketcrew_reexports_match_gateway(self):
        # Pure re-exports must preserve exact function identity.
        self.assertIs(gateway._norm_title, dedupe._norm_title)
        self.assertIs(gateway.title_similarity, dedupe.title_similarity)
        self.assertIs(gateway._source_ref, dedupe._source_ref)
        self.assertIs(gateway.duplicate_pairs, dedupe.duplicate_pairs)
        self.assertIs(gateway.is_review_job, dedupe.is_review_job)

        self.assertIs(gateway._layout, exports._layout)
        self.assertIs(gateway._node_label, exports._node_label)
        self.assertIs(gateway.export_canvas, exports.export_canvas)
        self.assertIs(gateway.export_excalidraw, exports.export_excalidraw)
        self.assertIs(gateway.export_mermaid, exports.export_mermaid)
        self.assertIs(gateway.export_obsidian_zip, exports.export_obsidian_zip)

        self.assertIs(gateway._norm_key, graph._norm_key)
        self.assertIs(gateway._link_index, graph._link_index)
        self.assertIs(gateway._ancestors, graph._ancestors)

        self.assertIs(gateway._parse_ts, insights._parse_ts)
        self.assertIs(gateway._age_hours, insights._age_hours)
        self.assertIs(gateway._age_text, insights._age_text)

        # DB-backed thin wrappers must exist on both gateway and sub-modules.
        for name, mod in (
            ("duplicate_candidates", dedupe),
            ("find_open_review", dedupe),
            ("find_open_followup", dedupe),
            ("_export_jobs", exports),
            ("links_payload", graph),
            ("backlinks_payload", graph),
            ("graph_payload", graph),
            ("compute_insights", insights),
            ("create_agent_record", demo),
            ("insert_job", demo),
            ("seed_demo", demo),
        ):
            self.assertTrue(callable(getattr(gateway, name)), name)
            self.assertTrue(callable(getattr(mod, name)), f"{mod.__name__}.{name}")

    def test_dedupe_title_similarity_and_duplicate_pairs(self):
        self.assertEqual(dedupe.title_similarity("랜딩 페이지 카피 작성", "랜딩 페이지 카피 작성"), 1.0)
        self.assertGreaterEqual(
            dedupe.title_similarity("랜딩 페이지 카피 수정", "랜딩 페이지 카피 수정하기"),
            0.85,
        )
        # Series jobs differing by numbers must not exceed duplicate threshold.
        self.assertLess(
            dedupe.title_similarity("주간 리뷰 1주차 정리", "주간 리뷰 2주차 정리"),
            0.85,
        )

        jobs = [
            {"id": 1, "parent_id": 10, "status": "pending", "to_agent": "a",
             "title": "온보딩 화면 카피 정리"},
            {"id": 2, "parent_id": 10, "status": "running", "to_agent": "b",
             "title": "온보딩 화면 카피 정리!"},
            {"id": 3, "parent_id": 10, "status": "pending", "to_agent": "b",
             "title": "[피드백 반영] #1 온보딩 화면 카피 정리", "source_job_id": 1},
            {"id": 4, "parent_id": 10, "status": "done", "to_agent": "a",
             "title": "온보딩 화면 카피 정리"},
        ]
        pairs = dedupe.duplicate_pairs(jobs)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["keep"]["id"], 1)
        self.assertEqual(pairs[0]["dup"]["id"], 2)
        self.assertEqual(dedupe.duplicate_pairs(jobs, dismissed={"1:2"}), [])

    def test_exports_open_formats(self):
        jobs = [
            {"id": 1, "parent_id": None, "kind": "goal", "status": "running",
             "to_agent": "coordinator", "title": "분기 목표", "due_date": "2026-12-31"},
            {"id": 2, "parent_id": 1, "kind": "task", "status": "pending",
             "to_agent": "dev", "title": "API 구현", "blocked_by": "[1]"},
        ]
        mmd = exports.export_mermaid(jobs)
        self.assertTrue(mmd.startswith("graph TD\n"))
        self.assertIn("J1 --> J2", mmd)
        self.assertIn("J1 -. 선행 .-> J2", mmd)

        canvas = exports.export_canvas(jobs)
        self.assertEqual(len(canvas["nodes"]), 2)
        self.assertEqual(len(canvas["edges"]), 2)

        scene = exports.export_excalidraw(jobs)
        self.assertEqual(scene["type"], "excalidraw")
        types = {el["type"] for el in scene["elements"]}
        self.assertEqual(types, {"rectangle", "text", "arrow"})

        raw_zip = exports.export_obsidian_zip(jobs)
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            names = set(zf.namelist())
            self.assertIn("00-index.md", names)
            self.assertIn("structure.canvas", names)
            self.assertIn("structure.mermaid.md", names)

    def test_gateway_wrappers_honor_runtime_db_patch(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with (
            patch.object(gateway, "DB_PATH", Path(temp.name) / "patched.db"),
            patch.object(gateway, "TOKENS_PATH", Path(temp.name) / "tokens.json"),
            patch.object(gateway, "DEMO", False),
        ):
            gateway.init_db()
            jid = gateway.insert_job("owner", "coordinator", "테스트 목표 [[#1]]", "goal")
            self.assertEqual(jid, 1)
            ins = gateway.compute_insights()
            self.assertIn("summary", ins)
            self.assertEqual(len(ins["goals"]), 1)
            links = gateway.links_payload()
            self.assertIn("targets", links)
            g = gateway.graph_payload()
            self.assertTrue(any(n["id"] == "job:1" for n in g["nodes"]))
            bl = gateway.backlinks_payload(1)
            self.assertEqual(bl["job"]["id"], 1)
            cands = gateway.duplicate_candidates("테스트 목표 [[#1]]", None)
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["id"], 1)

    def test_dockerfile_copies_modular_directories(self):
        text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY pocketcrew ./pocketcrew", text)
        self.assertIn("COPY static ./static", text)


class StaticAssetsHTTPTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patches = (
            patch.object(gateway, "DB_PATH", Path(temp.name) / "test.db"),
            patch.object(gateway, "DEMO", False),
            patch.dict(os.environ, {"GW_OWNER_CIDRS": "127.0.0.1/32",
                                    "GW_NOTIFY_CMD": "", "GW_NOTIFY_WEBHOOK": ""}),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        gateway.init_db()
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def raw_get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, dict(resp.getheaders()), body
        finally:
            conn.close()

    def test_dashboard_and_static_assets_served(self):
        base = f"http://127.0.0.1:{self.server.server_port}"
        with urlopen(base + "/dashboard", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode("utf-8")
            self.assertIn('<link rel="stylesheet" href="/static/dashboard.css">', html)
            self.assertIn('<script src="/static/graph.js"></script>', html)

        status, headers, css = self.raw_get("/static/dashboard.css")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/css; charset=utf-8")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn(b":root", css)

        status, headers, js = self.raw_get("/static/graph.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/javascript; charset=utf-8")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn(b"loadGraph", js)

        status, _, sw = self.raw_get("/sw.js")
        self.assertEqual(status, 200)
        self.assertIn(b"/static/dashboard.css", sw)
        self.assertIn(b"/static/graph.js", sw)

    def test_static_path_traversal_and_invalid_extensions_blocked(self):
        for bad_path in (
            "/static/../gateway.py",
            "/static/%2e%2e/gateway.py",
            "/static/%2e%2e%2fgateway.py",
            "/static/..%5cgateway.py",
            "/static/../../etc/passwd",
            "/static/does-not-exist.css",
            "/static/does-not-exist.py",
        ):
            status, _, body = self.raw_get(bad_path)
            self.assertEqual(status, 404, f"{bad_path} returned {status}: {body!r}")


if __name__ == "__main__":
    unittest.main()
