from contextlib import ExitStack
from pathlib import Path
import argparse
import json
import subprocess
import tempfile
import time

from bootstrap_flow import pc
from dashboard_flow import executable, rpc
from mesh_flow import enroll


def check(folder):
    with tempfile.TemporaryDirectory(prefix="guardian-quota-") as td, ExitStack() as stack:
        root = Path(td)
        lead = stack.enter_context(pc(root, folder, "Lead"))
        clients = [stack.enter_context(pc(root, folder, name)) for name in ("First", "Second")]
        lead_id = lead(path="/api/environment")["id"]
        devices = [enroll(lead, worker) for worker in clients]
        registry = root / "Lead" / "slots.db"
        desk = root / "Lead" / "desk.db"

        def send(name, user, amount, at, runtime, fail=False):
            data = dict(lead=lead_id, runtime=runtime, provider="agy", subject=user+"@example.invalid",
                        measured_at=at, windows=[dict(pool="Gemini Models", name="weekly", remaining=amount, reset=at+3600)])
            cmd = [executable(folder, "crew-monitor"), "guardian", "--slots", root / name / "slots.db"]
            result = subprocess.run(cmd, input=json.dumps(data).encode(), capture_output=True, timeout=15)
            assert (result.returncode != 0) == fail, result.stderr
            assert b"@example.invalid" not in result.stdout + result.stderr

        stamp = int(time.time()) - 30
        send("First", "one", 1.5, stamp, "hermes", True)
        send("First", "one", .5, stamp, "hermes")
        send("Second", "one", .4, stamp+1, "native")
        send("First", "two", 0, stamp+2, "hermes")
        send("First", "one", .3, stamp+3, "hermes")
        deadline = time.monotonic()+100
        while True:
            slots, state, history, fleet = rpc(folder, desk, registry, [
                ("slots", {}), ("observe", {}), ("quota_history", {}), ("fleet", {})])
            routes = state["guardian_routes"]
            if len(routes)==2 and max(r["at"] for r in routes)==stamp+3:
                break
            assert time.monotonic()<deadline, (routes,slots,history)
            time.sleep(2)
        assert set(r["peer"] for r in routes)==set(devices)
        assert all(r["observe_only"] for r in routes)
        assert len({r["number"] for r in routes})==1
        assert len(slots["slots"])==2 and not fleet["connections"]
        assert b"@example.invalid" not in json.dumps([state, history]).encode()
        by_slot = {}
        for row in history:
            by_slot.setdefault(row["slot"]["number"], row["windows"][0]["remaining"])
        assert sorted(by_slot.values())==[0,.3], by_slot
        print("PASS two guardian peers, one shared subscription, fallback account, return, no worker grant")


if __name__=="__main__":
    args=argparse.ArgumentParser()
    args.add_argument("--bin",type=Path,required=True)
    check(args.parse_args().bin.resolve())
