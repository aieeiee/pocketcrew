import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from project_flow import connect, exe


def exercise(folder):
    binary = exe(folder, "crew-project")
    with tempfile.TemporaryDirectory(prefix="situation-") as tmp:
        home = Path(tmp).resolve()
        root, other, state = [home/n for n in ("repo", "other", "state")]
        for p in (root, other, state):
            p.mkdir()

        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.org",
                                             "-c", "commit.gpgsign=false", "-c", "core.hooksPath="+str(other),
                                             *args], cwd=root).decode().strip()

        def save(path, value):
            path.write_text(json.dumps(value), encoding="utf8")
            return path

        git("init", "-q", "-b", "main")
        git("commit", "--allow-empty", "-qm", "initial")
        head, tree = git("rev-parse", "HEAD", "HEAD^{tree}").splitlines()
        git("update-ref", "refs/heads/private-branch", git("commit-tree", tree, "-p", head, "-m", "other"))
        profiles = save(state/"profiles.json", dict(roots=[dict(root=str(p)) for p in (root, other)]))
        records = state/"records.json"
        settings = dict(project="sample", repository=str(root), records=str(records))
        config = save(state/"probe.json", settings)
        source = dict(root=str(root), project="sample", ttl=300, program=sys.executable,
                      args=["-I", "-B", str(Path(__file__).resolve().with_name("project_probe.py")), str(config)])
        sources = save(state/"project-sources.json", [source])
        now = int(time.time())
        req = dict(id="check", kind="test", target="host")
        proof = dict(**req, head=head, tree=tree, result="pass", artifact="a"*64, at=now)
        job = dict(id="task", worker="one", session="two", state="running", at=now, progress_at=now)
        hold = dict(id="old", state="hold", at=now-1)
        approve = dict(id="new", state="approved", at=now, supersedes="old")
        base = dict(project="sample", gate=dict(head=head, at=now, target="v1", blocks=[], mismatch=[], notices=[]),
                    jobs=[job], proofs=[proof], required=[req], goals=[dict(id="first", requires=["check"])],
                    decisions=[hold, approve])
        for path, worker in [(root, True), (other, False)]:
            with connect(binary, profiles, path, "observer", worker) as c:
                assert not any(t["name"].startswith("project_") for t in c.rpc("tools/list", {})["result"]["tools"])
                c.call("project_status", fail=True)
        with connect(binary, profiles, root, "observer") as c:
            def report(tool="status", **changes):
                save(records, dict(base, **changes))
                return c.call("project_"+tool)
            tools = [t for t in c.rpc("tools/list", {})["result"]["tools"] if t["name"].startswith("project_")]
            assert len(tools) == 6 and all(t["annotations"]["readOnlyHint"] for t in tools)
            c.call("project_status", fail=True, program="invalid")
            v = report()
            assert v["state"] == "REVIEW" and not v["release"] and not v["execution"], v
            assert report("goals")["data"]["superseded"] == ["old"]
            assert report("handoff", decisions=[hold])["handoff"]["priority"] == "reconcile_owner_hold"
            assert report(decisions=[hold, dict(approve, goal="first")])["state"] == "HOLD"
            assert report("work", jobs=[dict(job, progress_at=now-600)])["data"]["rows"][0]["state"] == "stalled"
            assert report(jobs=[dict(job, state="completed")])["state"] == "UNKNOWN"
            assert report(jobs=[job, job])["state"] == "UNKNOWN"
            assert report(gate=None)["state"] == "UNKNOWN"
            assert report(gate=dict(base["gate"], blocks=["failed"]))["state"] == "HOLD"
            for delta in [dict(head="b"*40), dict(tree="c"*40), dict(target="other"), dict(kind="other"),
                          dict(at=now-600), dict(at=now+600), dict(artifact=None)]:
                assert report("evidence", proofs=[dict(proof, **delta)])["data"]["missing"] == ["check"]
            info = report("git", board_head="b"*40)
            assert info["data"]["candidate"]["unmerged"] == 1 and info["data"]["board_match"] is False
            assert "private-branch" not in json.dumps(info)
            db = home/"sessions.sqlite"
            with sqlite3.connect(db) as conn:
                conn.executescript("""
                CREATE TABLE orchestration_v2_projection_threads(thread_id,deleted_at,archived_at,project_id);
                CREATE TABLE orchestration_v2_projection_runs(thread_id,run_id,provider,status,requested_at,completed_at,ordinal);
                INSERT INTO orchestration_v2_projection_threads VALUES('mcp:11111111-a',NULL,NULL,'test');
                INSERT INTO orchestration_v2_projection_threads VALUES('mcp:11111111-b',NULL,NULL,'other');
                INSERT INTO orchestration_v2_projection_threads VALUES('mcp:11111111-c',NULL,1,'test');
                INSERT INTO orchestration_v2_projection_runs VALUES('mcp:11111111-a','restricted','sample','completed',
                '2020-01-01T00:00:00Z','2020-01-01T00:01:00Z',1);
                """)
            conn.close()
            save(config, dict(settings, t3=str(db), t3_project="test", assignments={"mapped":{"thread":"11111111"}}))
            jobs = report("work")
            assert jobs["data"]["session_history"]["threads"] == 1 and "session_history_stale" in jobs["gaps"]
            assert jobs["data"]["counts"]["run_completed"] == 1 and "restricted" not in json.dumps(jobs)
            save(config, settings)
            (root/"new").write_text("dirty")
            assert report("evidence")["data"]["missing"] == ["check"]
            assert report(project="wrong")["state"] == "UNKNOWN"
        save(sources, [dict(source, program=str(home/"missing"))])
        with connect(binary, profiles, root, "observer") as c:
            assert c.call("project_status")["state"] == "UNKNOWN"
        assert not list(state.glob("desk-*"))
    print("PASS: six reports, scope, no lease, Git, decisions, session metadata, proof and failure checks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path, required=True)
    exercise(parser.parse_args().bin.resolve())
