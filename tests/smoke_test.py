#!/usr/bin/env python3
"""Smoke test: boot the gateway on a temp port/DB/tokens and verify
health, job creation, execution blocks, and the completion gate."""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 18787
URL = f"http://127.0.0.1:{PORT}"
TOKENS = {"owner": "test-owner-token", "coordinator": "test-coord-token"}


def call(method, path, payload=None, token="owner", raw=None):
    data = raw if raw is not None else (
        json.dumps(payload).encode() if payload is not None else None)
    req = urllib.request.Request(URL + path, method=method, data=data,
                                 headers={
                                     "Authorization": f"Bearer {TOKENS[token]}",
                                     "Content-Type": "application/json",
                                     "User-Agent": "pocketcrew-smoke/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read()
            try:
                return resp.status, json.loads(body)
            except ValueError:
                return resp.status, body
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        tokens_file = Path(tmp) / "tokens.json"
        tokens_file.write_text(json.dumps(TOKENS))
        env = {**os.environ, "GW_PORT": str(PORT), "GW_BIND": "127.0.0.1",
               "GW_DB": str(Path(tmp) / "test.db"),
               "GW_TOKENS_FILE": str(tokens_file), "GW_OWNER_CIDRS": ""}
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "gateway.py")], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(50):
                try:
                    code, r = call("GET", "/health")
                    if code == 200 and r.get("ok"):
                        break
                except Exception:
                    time.sleep(0.2)
            else:
                raise AssertionError("gateway did not come up")

            code, r = call("POST", "/jobs", {
                "to_agent": "coordinator", "kind": "goal",
                "title": "smoke goal", "acceptance": "done when tested"})
            assert code in (200, 201), (code, r)
            gid = r["job"]["id"]
            code, r = call("POST", "/jobs", {
                "to_agent": "coordinator", "kind": "epic", "parent_id": gid,
                "title": "smoke epic", "acceptance": "epic done"})
            eid = r["job"]["id"]
            code, r = call("POST", "/jobs", {
                "to_agent": "coordinator", "kind": "story", "parent_id": eid,
                "title": "smoke story", "acceptance": "story done"})
            sid = r["job"]["id"]
            code, r = call("POST", "/jobs", {
                "to_agent": "coordinator", "kind": "task", "parent_id": sid,
                "title": "smoke task"})
            tid = r["job"]["id"]

            call("POST", f"/jobs/{tid}/claim", {}, token="coordinator")
            code, _ = call("POST", f"/jobs/{tid}/complete",
                           {"result": "x"}, token="coordinator")
            assert code == 409, f"complete without output should 409, got {code}"

            code, r = call("POST", f"/jobs/{tid}/updates", {
                "type": "decision", "title": "A or B?",
                "body": "options A/B, recommend A"}, token="coordinator")
            assert code == 201, (code, r)
            dec = r["update_id"]
            code, r = call("POST", f"/jobs/{tid}/files?name=out.txt",
                           token="coordinator", raw=b"hello output")
            assert code == 201, (code, r)
            fid = r["update_id"]
            code, data = call("GET", f"/files/{fid}")
            assert code == 200 and data == b"hello output", (code, data)

            code, _ = call("POST", f"/jobs/{tid}/complete",
                           {"result": "x"}, token="coordinator")
            assert code == 409, "open decision should block completion"
            code, _ = call("POST", f"/updates/{dec}/resolve",
                           {"status": "approved", "note": "A"})
            assert code == 200
            code, r = call("POST", f"/jobs/{tid}/complete",
                           {"result": "done"}, token="coordinator")
            assert code == 200 and r["job"]["status"] == "done", (code, r)
            # team templates: list + one-click apply
            code, r = call("GET", "/templates")
            assert code == 200 and len(r["templates"]) == 3, (code, r)
            code, r = call("POST", "/templates/dev/apply", {})
            assert code == 201 and r["goal_id"] and len(r["agents"]) == 4, (code, r)
            assert all(a["token"] for a in r["agents"])
            code, r = call("GET", "/jobs?limit=100")
            kinds = {j["kind"] for j in r["jobs"]}
            assert {"goal", "epic", "story", "task"} <= kinds, kinds
            # planning harness: vague goal -> goal + planning epic
            code, r = call("POST", "/planning/start", {
                "title": "grow the channel", "brief": "weekly uploads"})
            assert code == 201, (code, r)
            assert r["goal_id"] and r["planning_epic_id"]
            assert r["coordinator"] == "coordinator"
            code, r = call("GET", f"/jobs/{r['planning_epic_id']}")
            body = r["job"]["body"]
            assert "기획 하네스" in body and "질문 먼저" in body, body[:200]
            assert "검수기준" in body and "blocked_by" in body
            assert r["job"]["kind"] == "epic"
            assert r["job"]["to_agent"] == "coordinator"
            code, _ = call("POST", "/planning/start", {"title": ""})
            assert code == 400, code
            code, r = call("POST", "/jobs", {
                "to_agent": "coordinator", "kind": "story", "parent_id": eid,
                "title": "unsplit story", "acceptance": "split later"})
            assert code in (200, 201), (code, r)
            # insights: bottlenecks + plain-language summary + viz data
            code, r = call("GET", "/insights")
            assert code == 200, (code, r)
            assert r["summary"]["headline"] and r["summary"]["sentences"]
            assert isinstance(r["bottlenecks"], list)
            assert r["goals"] and "pct" in r["goals"][0]
            assert len(r["trend_7d"]) == 7
            assert r["counts"]["done_7d"] >= 1  # smoke task just finished
            types = {b["type"] for b in r["bottlenecks"]}
            assert "unsplit_story" in types, types  # planning epic's story
            for b in r["bottlenecks"]:
                assert b["detail"] and b["suggestion"] and b["severity"] >= 1
            # exports: open formats, structurally valid
            import io, zipfile
            code, data = call("GET", "/export/obsidian.zip")
            assert code == 200 and isinstance(data, bytes)
            z = zipfile.ZipFile(io.BytesIO(data))
            names = z.namelist()
            assert "00-index.md" in names and "structure.canvas" in names
            assert any(n.endswith(".md") for n in names)
            canvas = json.loads(z.read("structure.canvas"))
            assert canvas["nodes"] and canvas["edges"]
            assert all("x" in n and "y" in n for n in canvas["nodes"])
            code, canvas = call("GET", "/export/canvas")
            assert canvas["nodes"] and canvas["edges"]
            code, scene = call("GET", "/export/excalidraw")
            assert scene["type"] == "excalidraw" and scene["elements"]
            assert any(e["type"] == "rectangle" for e in scene["elements"])
            assert any(e["type"] == "arrow" for e in scene["elements"])
            code, data = call("GET", "/export/mermaid")
            text = data.decode() if isinstance(data, bytes) else data
            assert text.startswith("graph TD") and "-->" in text
            print("smoke test OK")
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def demo_test():
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GW_PORT": str(PORT + 1), "GW_BIND": "127.0.0.1",
               "GW_DB": str(Path(tmp) / "demo.db"), "GW_DEMO": "1",
               "GW_TOKENS_FILE": str(Path(tmp) / "tokens.json"),
               "GW_OWNER_CIDRS": ""}
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "gateway.py")], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = f"http://127.0.0.1:{PORT + 1}"
        try:
            for _ in range(50):
                try:
                    with urllib.request.urlopen(base + "/health", timeout=5) as resp:
                        if json.loads(resp.read()).get("demo"):
                            break
                except Exception:
                    time.sleep(0.2)
            else:
                raise AssertionError("demo gateway did not come up")
            with urllib.request.urlopen(base + "/jobs?limit=100", timeout=5) as resp:
                jobs = json.loads(resp.read())["jobs"]
            types = {u["type"] for j in jobs for u in j.get("updates", [])}
            assert {"decision", "blocker", "output", "answer"} <= types, types
            with urllib.request.urlopen(base + "/insights", timeout=5) as resp:
                ins = json.loads(resp.read())
            assert ins["summary"]["sentences"], ins
            btypes = {b["type"] for b in ins["bottlenecks"]}
            assert {"blocker", "stale_decision", "overdue",
                    "dependency", "review_waiting",
                    "unsplit_story"} <= btypes, btypes
            assert ins["current_sprint"] and ins["current_sprint"]["pct"] > 0
            assert ins["counts"]["done_7d"] >= 3
            req = urllib.request.Request(base + "/jobs", method="POST",
                                         data=b"{}",
                                         headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=5)
                raise AssertionError("demo mode must be read-only")
            except urllib.error.HTTPError as e:
                assert e.code == 403, e.code
            print("demo test OK")
        finally:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    main()
    demo_test()
