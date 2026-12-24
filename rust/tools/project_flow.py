import argparse
from contextlib import contextmanager, ExitStack
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from handoff_flow import Chat, exe


@contextmanager
def connect(binary, config, cwd, actor, worker=False):
    command = [binary, config, actor] + (["worker"] if worker else [])
    with subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
        try:
            yield Chat(p)
        finally:
            p.stdin.close()
            assert p.wait(8) == 0


def snapshot(path):
    with sqlite3.connect(path.with_suffix(".monitor.sqlite")) as db:
        db.execute("CREATE TABLE snapshots(name TEXT PRIMARY KEY,at INTEGER,body TEXT)")
        now = int(time.time())
        record = dict(driver="agy", signed_in=True, slot=dict(number=4, alias="NEVER_EXPORT"),
                      windows=[dict(pool="Gemini Models", name="weekly", reset=now-1, remaining=0.9)])
        for key, body in [("accounts", dict(at=now, accounts=[record], device="NEVER_EXPORT")),
                          ("peers", [dict(online=True, id="NEVER_EXPORT")])]:
            db.execute("INSERT INTO snapshots VALUES(?,?,?)", (key, now, json.dumps(body)))
    db.close()


def exercise(folder):
    binary = exe(folder, "crew-project")
    with tempfile.TemporaryDirectory(prefix="project-check-") as tmp, ExitStack() as stack:
        base = Path(tmp).resolve()
        first, second, home = (base / name for name in ("one", "two", "state"))
        for path in first, second, home, first / "nested":
            path.mkdir()
        config = home / "profiles.json"
        registry = home / "slots.db"
        snapshot(registry)
        config.write_text(json.dumps(dict(roots=[dict(root=str(first)), dict(root=str(second))],
                                          registry=str(registry))), encoding="utf-8")
        chat = lambda *args: stack.enter_context(connect(binary, config, *args))
        other = chat(first / "nested", "elsewhere")
        assert other.call("status") == {"bound":False, "mine":False}
        other.call("tasks", fail=True)
        a = chat(first, "one")
        b = chat(first, "two")
        c = chat(second, "one")
        worker = chat(first, "author", True)
        view = a.call("observe")
        assert view["execution"] is False and view["release"] is False
        assert "NEVER_EXPORT" not in json.dumps(view)
        assert view["fleet"]["online"] == 1
        assert view["fleet"]["accounts"][0]["windows"][0]["remaining"] is None
        assert not list(home.glob("desk-*"))
        for name in ("peer_job", "dispatch", "slots", "devices", "fleet", "pressure"):
            a.call(name, fail=True)
        worker.call("observe", fail=True)
        a.call("observe", fail=True, path=str(second))
        a_tools = {entry["name"] for entry in a.rpc("tools/list", {})["result"]["tools"]}
        assert not a_tools.intersection({"peer_job","dispatch","slots","devices","fleet","pressure"})
        lead = a.call("status")
        assert lead["bound"] and lead["mine"] and not b.call("status")["mine"]
        assert c.call("status")["mine"]
        a.call("checkpoint", epoch=lead["epoch"], summary="synthetic", next="one-only")
        a.call("task_add", epoch=lead["epoch"], title="synthetic", scope="one", acceptance="isolated")
        assert worker.call("task_claim")["scope"] == "one"
        assert c.call("tasks")["total"] == 0
        assert "one-only" not in json.dumps(c.call("status"))
        a.call("lead_release", epoch=lead["epoch"])
        new = b.call("status")
        assert new["mine"] and new["checkpoint"]["next"] == "one-only"
        a.call("checkpoint", fail=True, epoch=lead["epoch"], summary="old", next="old")
        assert len(list(home.glob("desk-*/desk.db"))) == 2
        assert not list(first.rglob("*.db")) and not list(second.rglob("*.db"))
        for invalid in (dict(roots=[dict(root=str(first)),dict(root=str(first))]),
                        dict(roots=[dict(root=str(base))]),dict(roots=[dict(root="relative")])):
            config.write_text(json.dumps(invalid),encoding="utf-8")
            bad = subprocess.run([binary,config,"one"],cwd=first,input=b"",capture_output=True,timeout=8)
            assert bad.returncode != 0 and not bad.stdout
    print("PASS unbound, redaction, stale quota, tool restrictions, independent desks, handoff, stale writer, invalid roots")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", required=True, type=Path)
    exercise(parser.parse_args().bin.resolve())
