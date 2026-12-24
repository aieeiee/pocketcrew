import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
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
    with tempfile.TemporaryDirectory(prefix="dispatch-") as tmp, ExitStack() as stack:
        base = Path(tmp).resolve()
        first, second, state = [base / name for name in ("one", "two", "state")]
        for path in first, second, state:
            path.mkdir()
        config = state / "profiles.json"
        registry = state / "test.db"
        config.write_text(json.dumps(dict(roots=[dict(root=str(first)), dict(root=str(second))],
                                          registry=str(registry))), encoding="utf8")
        at = int(time.time()) - 12

        def run(action, value, fail=False):
            p = subprocess.run([exe(folder, "crew-accounts"), action, registry],
                               input=json.dumps(value).encode(), capture_output=True, timeout=10)
            assert bool(p.returncode) == fail, p.stderr

        for i, key in enumerate("aabcd"):
            window = dict(pool="all", name="weekly", remaining=.8 if key != "d" else .1, reset=at+500)
            user = dict(driver="claude", profile="default", state="in", identity=key*64, windows=[window])
            device = dict(device=f"host{i}", name=f"node{i}", at=at+i)
            run("ingest", dict(device, os="windows", rows=[user]))
            sample = dict(device, cpu_percent=10+i, memory_mib=4096, disk_mib=10000,
                          commit_mib=500 if key == "c" else 5000)
            run("capacity", sample)
            run("capacity", sample, True)
            run("capacity", dict(sample, at=at+8, name="wrong"), True)
        db = stack.enter_context(closing(sqlite3.connect(registry)))

        def chat(name, worker=True, root=first):
            return stack.enter_context(connect(exe(folder, "crew-project"), config, root, name, worker))

        def ready(worker, i, n, **kw):
            return worker.call("worker_ready", device=f"host{i}", provider="Claude", number=n, **kw)

        lead = chat("leader", False)
        view = lead.call("worker_pool")
        assert view["eligible_pairs"] == 3 and not view["ready"], view
        assert "a"*64 not in json.dumps(view)
        assert not list(state.glob("desk-*"))
        assert view["exclusions_by_device"]["host3"]["commit"] == 1
        assert view["exclusions_by_device"]["host4"]["reserve"] == 1
        assert "commit" in lead.call("worker_pool", device="host3")["pairs"][0]["reasons"]
        lead.call("worker_pool", device="unknown", fail=True)
        epoch = lead.call("status")["epoch"]
        a, b, c, idle = [chat(name) for name in ("alpha", "beta", "gamma", "idle")]
        for i in range(2):
            lead.call("task_add", epoch=epoch, title=f"task{i}", scope=f"part{i}", acceptance="tested")
        assert not lead.call("worker_distribute", epoch=epoch)["assigned"]
        ready(a, 0, 2, fail=True)
        ready(a, 0, 1)
        chat("alpha").call("task_claim", fail=True)
        ready(b, 1, 1)
        ready(c, 2, 2)
        assert len(lead.call("worker_pool")["ready"]) == 3
        lead.call("worker_distribute", epoch=epoch+1, fail=True)
        result = lead.call("worker_distribute", epoch=epoch, request_id="batch")
        assert [r["actor"] for r in result["assigned"]] == ["alpha", "gamma"], result
        assert lead.call("worker_distribute", epoch=epoch, request_id="batch")["replayed"]
        assert not lead.call("worker_distribute", epoch=epoch)["assigned"]
        assert idle.call("task_claim") is None and b.call("task_claim") is None
        other = chat("other", False, second)
        assert other.call("worker_pool")["eligible_pairs"] == 0
        ready(chat("remote", True, second), 1, 1, fail=True)
        item = result["assigned"][0]
        a.call("task_report", id=item["id"], lease=item["lease"], outcome="ready", evidence="premature", fail=True)
        with db:
            db.execute("UPDATE device_capacity SET cpu=100 WHERE device='host0'")
        a.call("task_claim", fail=True)
        with db:
            db.execute("UPDATE device_capacity SET cpu=15 WHERE device='host0'")
        one = a.call("task_claim")
        two = c.call("task_claim")
        assert one["status"] == two["status"] == "running"
        a.call("task_report", id=one["id"], lease=one["lease"], outcome="ready", evidence="ok")
        assert not lead.call("worker_distribute", epoch=epoch)["assigned"]
        assert idle.call("task_claim") is None
        c.call("task_report", id=two["id"], lease=two["lease"], outcome="ready", evidence="ok")
        ready(c, 2, 2)
        assert len(lead.call("worker_distribute", epoch=epoch)["assigned"]) == 2
        for worker, expected in [(c, one), (b, two)]:
            review = worker.call("task_claim")
            assert review["status"] == "reviewing" and review["id"] == expected["id"]
            assert worker.call("task_review", id=review["id"], lease=review["lease"],
                               accept=True, evidence="verified")["status"] == "done"
        lead.call("task_add", epoch=epoch, title="recovery", scope="separate", acceptance="tested")
        ready(a, 0, 1)
        pending = lead.call("worker_distribute", epoch=epoch)["assigned"][0]
        with closing(sqlite3.connect(registry)) as lookup:
            project = lookup.execute("SELECT project FROM worker_seats WHERE task=?", (pending["id"],)).fetchone()[0]
        def matches(path):
            with closing(sqlite3.connect(path)) as journal:
                return journal.execute("SELECT opaque_id FROM desk_identity").fetchone()[0] == project
        desk = next(path for path in state.glob("desk-*/desk.db") if matches(path))

        def expire():
            with closing(sqlite3.connect(desk)) as journal, journal:
                body = json.loads(journal.execute("SELECT body FROM desk").fetchone()[0])
                task = next(t for t in body["tasks"] if t["id"] == pending["id"])
                task["holder"]["expires"] = at
                journal.execute("UPDATE desk SET body=?", (json.dumps(body),))

        expire()
        ready(c, 2, 2)
        new = lead.call("worker_distribute", epoch=epoch)
        assert new["returned_unclaimed"] == [pending["id"]]
        assert new["assigned"][0]["lease"] > pending["lease"]
        assert a.call("task_claim") is None
        active = c.call("task_claim")
        expire()
        assert not lead.call("worker_distribute", epoch=epoch)["returned_unclaimed"]
        ready(idle, 2, 2, fail=True)
        lead.call("task_decide", id=active["id"], lease=active["lease"], epoch=epoch,
                  decision="cancel", reason="test")
        ready(idle, 2, 2)
        with db:
            db.execute("UPDATE quota_samples SET at=at-1500")
        assert not lead.call("worker_pool")["eligible_pairs"]
        with db:
            db.execute("UPDATE quota_samples SET at=at+1500")
            db.execute("UPDATE device_capacity SET at=at-300")
        assert not lead.call("worker_pool")["eligible_pairs"]
        with db:
            db.execute("UPDATE device_capacity SET at=at+300")
        rival = chat("rival", True, second)
        ready(rival, 2, 2)
        other_epoch = other.call("status")["epoch"]
        for client, era in [(lead, epoch), (other, other_epoch)]:
            client.call("task_add", epoch=era, title="race", scope="independent", acceptance="test")
        with ThreadPoolExecutor(2) as executor:
            jobs = [executor.submit(client.call, "worker_distribute", epoch=era)
                    for client, era in [(lead, epoch), (other, other_epoch)]]
            winners = [worker for worker, job in zip([idle, rival], jobs) if job.result()["assigned"]]
        assert len(winners) == 1
        with db:
            db.execute("UPDATE account_bindings SET state='out' WHERE device='host2'")
        winners[0].call("task_claim", fail=True)
        print("PASS distributed claims, shared quota, independent review, expiration, pressure, cross-project race and logout")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path, required=True)
    exercise(parser.parse_args().bin.resolve())
