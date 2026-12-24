import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from project_flow import connect, exe
from runner_flow import Trial


def fixture():
    build = subprocess.check_output(["cargo", "test", "--offline", "--locked", "--lib",
                                     "--no-run", "--message-format=json", "-j", "2"],
                                    cwd=Path(__file__).resolve().parents[1])
    return next(row["executable"] for row in map(json.loads, build.splitlines())
                if row.get("executable") and row["profile"]["test"])


def exercise(folder, continuous, driver):
    harness = fixture()
    with tempfile.TemporaryDirectory(prefix="relay-") as tmp:
        base = Path(tmp).resolve()
        trial = Trial(base, folder)
        (base / "relay-fixture").touch()
        (base / f"{driver}.weekly").write_text("90")
        state = base / "state"
        state.mkdir()
        root = base / "project"
        root.mkdir()
        config = state / "profiles.json"
        db = state / "slots.db"
        config.write_text(json.dumps(dict(roots=[dict(root=str(root))], registry=str(db))))
        email = "second@example.invalid" if driver == "agy" else "first@example.invalid"
        account = hashlib.sha256(f"pocketcrew-identity-v1\0{driver}\0{email}".encode()).hexdigest()
        t = int(time.time()) - 1
        device = dict(device="station", name="client", at=t)
        user = dict(driver=driver, profile="default", identity=account, state="in",
                    windows=[dict(pool="Gemini Models" if driver == "agy" else "*", name="weekly", remaining=.9, reset=t+500)])
        for action, row in [("ingest", dict(device, os="windows", peer="e"*32, rows=[user])),
                            ("capacity", dict(device, cpu_percent=12, memory_mib=6000,
                                              disk_mib=12000, commit_mib=6000))]:
            subprocess.run([exe(folder, "crew-accounts"), action, db],
                           input=json.dumps(row).encode(), check=True, capture_output=True)
        binary = exe(folder, "crew-project")
        relay = None
        events = base / "events.log"

        def tick():
            if relay is not None:
                assert relay.poll() is None
                rows = events.read_text().splitlines()
                return json.loads(rows[-1]) if rows else dict(links=0, states={})
            return json.loads(subprocess.check_output([binary, config, "service", "relay-once"],
                                                      cwd=root, timeout=12))

        def wait(predicate, seconds=22):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if peer.poll() is not None:
                    raise RuntimeError("loopback peer stopped")
                result = tick()
                if predicate(result):
                    return
                time.sleep(.45)
            raise AssertionError(result)

        assert tick()["links"] == 0
        trial.command("once")
        with subprocess.Popen([harness, "--ignored", "--exact",
                               "pairing::saved::tests::relay_fixture", "--nocapture"],
                              **trial.process) as peer:
            try:
                if continuous:
                    with events.open("wb") as stream:
                        relay = subprocess.Popen([binary, config, "service", "relay"], cwd=root,
                                                 stderr=stream, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                with connect(binary, config, root, "lead") as lead:
                    wait(lambda s: s["states"].get("ready") == 1)
                    epoch = lead.call("status")["epoch"]
                    assert len(lead.call("worker_pool")["ready"]) == 1
                    for index in range(2):
                        if index:
                            (base / "changed-login").touch()
                            (base / "agy.user").write_text("replacement")
                        lead.call("task_add", epoch=epoch, title="Summarize",
                                  scope=f"example-{index}", acceptance="Short answer")
                        if driver == "agy" and not index:
                            with connect(binary, config, root, "author", True) as author:
                                draft = author.call("task_claim")
                                author.call("task_report", id=draft["id"], lease=draft["lease"], outcome="ready", evidence="draft")
                        assignment = lead.call("worker_distribute", epoch=epoch)["assigned"][0]
                        wait(lambda s: s["states"] == {"dispatched": 1})
                        assert not lead.call("worker_pool")["ready"]
                        wait(lambda s: s["states"].get("reported") == 1)
                        result = lead.call("task_get", id=assignment["id"])
                        if not index:
                            if driver == "agy":
                                assert result["status"] == "done" and "Independent fixture" in result["review_evidence"], result
                            else:
                                assert result["status"] == "review_ready" and "Synthetic answer" in result["evidence"], result
                            wait(lambda s: s["states"] == {"ready": 1})
                        else:
                            assert result["status"] == "blocked", result
                            wait(lambda s: s["states"] == {"held": 1})
                    assert len(list(trial.trace.glob(f"*.{driver}.turn"))) == 1
                    with closing(sqlite3.connect(db)) as conn:
                        assert conn.execute("SELECT count(*) FROM peer_outbox WHERE prompt=''").fetchone()[0] == 2
                        assert conn.execute("SELECT count(*) FROM worker_seats WHERE task IS NOT NULL").fetchone()[0] == 0
                    (base / "revoke").touch()
                    wait(lambda s: not s["links"])
                    assert not lead.call("worker_pool")["ready"]
            finally:
                (base / "stop").touch()
                if relay is not None:
                    relay.terminate()
                    relay.wait(8)
                assert peer.wait(12) == 0
        print("PASS loopback enrollment, automatic offer, MCP assignment, isolated CLI, result, idle, login change, revocation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--continuous", action="store_true")
    parser.add_argument("--driver", choices=["codex", "agy"], default="codex")
    args = parser.parse_args()
    exercise(args.bin.resolve(), args.continuous, args.driver)
