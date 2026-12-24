import argparse
import concurrent.futures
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
    with tempfile.TemporaryDirectory(prefix="ledger-test-") as temp:
        base = Path(temp).resolve()
        root, state = base/"project", base/"state"
        root.mkdir()
        state.mkdir()
        registry = state/"test.db"
        config = state/"profiles.json"
        config.write_text(json.dumps(dict(roots=[dict(root=str(root))], registry=str(registry))))
        binary = exe(folder, "crew-accounts")
        t = int(time.time()) - 80

        def run(action, value=None, fail=False):
            p = subprocess.run([binary, action, registry], input=json.dumps(value).encode(),
                               capture_output=True, timeout=15)
            assert (p.returncode != 0) == fail, p.stderr
            if not fail:
                return json.loads(p.stdout)

        win = dict(pool="all", name="weekly", remaining=0.4, reset=t+500)
        user = dict(driver="claude", profile="default", state="in", identity="a"*64, windows=[win])
        base_row = dict(device="first", name="one", os="linux", rows=[user], at=t)
        run("ingest", base_row)
        run("ingest", dict(base_row, rows=[user, dict(user, profile="another")], at=t+1))
        other = dict(base_row, device="second", name="two", os="windows")
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda n: run("ingest", dict(other, at=t+n)), range(1, 6)))
        view = run("read")
        assert len(view["accounts"]) == 1 and len(view["devices"]) == 2
        assert user["identity"] not in json.dumps(view) and "another" not in json.dumps(view)
        assert view["accounts"][0]["windows"][0]["remaining"] == .4
        assert not run("ingest", base_row)["updated"]
        for bad in [dict(base_row, at=t+600), dict(base_row, at=t+6, name="changed"),
                    dict(base_row, at=t+6, rows=[user, user]),
                    dict(base_row, at=t+6, rows=[dict(user, state="out")]),
                    dict(base_row, at=t+6, rows=[dict(user, windows=[dict(win, remaining=2)])])]:
            run("ingest", bad, True)
        run("ingest", dict(base_row, at=t+7, rows=[dict(user, identity="b"*64, windows=[])]))
        status = run("read")
        assert len(status["accounts"]) == 2 and status["accounts"][1]["windows"] == []
        assert [b["slot"]["number"] for b in status["devices"][0]["bindings"] if b["state"] == "in"] == [2]
        sample = dict(device="first", at=t+8, windows=[dict(win, reset=t+65)], identity="b"*64)
        run("sample", dict(sample, identity="a"*64), True)
        run("sample", sample)
        expired = run("read")["accounts"][1]["windows"][0]
        assert expired["remaining"] is None and expired["last_remaining"] == .4
        run("ingest", dict(base_row, at=t+9, os="unknown", rows=[], offline=True))
        run("sample", dict(sample, at=t+10), True)
        view = run("read")
        assert view["devices"][0]["state"] == "offline"
        assert all("slot" not in r for r in view["devices"][0]["bindings"])
        with sqlite3.connect(registry) as db:
            assert db.execute("select count(*) from quota_samples").fetchone() == (2,)
            assert db.execute("select count(*) from fleet").fetchone() == (0,)
            db.execute("update account_devices set checked=0")
        db.close()
        with connect(exe(folder, "crew-project"), config, root, "lead") as c:
            assert c.call("account_ledger")["devices"][1]["state"] == "stale"
            c.call("account_ledger", fail=True, program="forbidden")
        with connect(exe(folder, "crew-project"), config, root, "worker", True) as c:
            c.call("account_ledger", fail=True)
        assert not list(state.glob("desk-*"))
    print("PASS duplicate profiles, concurrency, switching, offline, stale, invalid input, quota, MCP isolation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path, required=True)
    exercise(parser.parse_args().bin.resolve())
