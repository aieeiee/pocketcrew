"""Real stdio processes, isolated SQLite desk, no provider or Git access."""
from contextlib import contextmanager
from pathlib import Path
import argparse, json, os, subprocess, tempfile, time, uuid

def exe(folder,name):
    return folder / (name+(".exe" if os.name=="nt" else ""))

class Chat:
    def __init__(self, proc):
        self.proc = proc
        self.counter = 0
        self.rpc("initialize",{"protocolVersion":"2025-06-18"})

    def rpc(self, method, params):
        self.counter += 1
        req = dict(jsonrpc="2.0",id=self.counter,method=method,params=params)
        self.proc.stdin.write((json.dumps(req)+"\n").encode())
        self.proc.stdin.flush()
        out = json.loads(self.proc.stdout.readline())
        assert out["id"] == self.counter
        return out

    def call(self, name, fail=False, **params):
        if not name.startswith("project_") and name not in ("status","task_get","tasks","slots","fleet","events","inbox","observe","account_ledger","worker_pool"):
            params.setdefault("request_id",uuid.uuid4().hex)
        out=self.rpc("tools/call",dict(name=name,arguments=params))
        if "error" in out:
            assert fail, out
            return out["error"]
        result=out["result"]
        assert result["isError"] == fail, result
        value=result["content"][0]["text"]
        return value if fail else json.loads(value)

@contextmanager
def chat(folder, root, actor, role="lead", ttl=5):
    cmd = [exe(folder,"crew-mcp"),"--db",root/"desk.db","--role",role,"--actor",actor,"--ttl",str(ttl)]
    if role=="lead":
        cmd.append("--auto-lead")
    with subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE) as p:
        try:
            yield Chat(p)
        finally:
            p.stdin.close()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                raise

def check(folder):
    with tempfile.TemporaryDirectory(prefix="crew-handoff-") as d:
        root=Path(d).resolve()
        with chat(folder,root,"one") as a, chat(folder,root,"two") as b, chat(folder,root,"spare") as c, chat(folder,root,"manual","worker") as w:
            assert a.call("status")["mine"]
            assert b.call("status")["mine"] is False
            rules=dict(epoch=1,title="isolated example",scope="test",acceptance="new proof")
            b.call("dispatch",fail=True,**rules)
            a.call("checkpoint",epoch=1,summary="approved",next="review")
            a.call("dispatch",fail=True,paths=["../private"],**rules)
            a.call("dispatch",fail=True,provider="test",number=1,review_provider="test",review_number=1,**rules)
            task=a.call("dispatch",**rules)
            assert task["managed"] and task["status"]=="queued"
            assert w.call("task_claim") is None
            w.call("fleet",fail=True)
            time.sleep(6)
            assert a.proc.poll() is None
            new=b.call("status")
            assert new["mine"] and new["epoch"]==2 and new["checkpoint"]["next"]=="review"
            assert c.call("status")["mine"] is False
            a.call("status",fail=True)
            a.call("dispatch",fail=True,**dict(rules,epoch=2,scope="stale"))
            assert b.call("task_get",id=1)["status"]=="queued"
            assert not (root/"slots.db").exists()
        print("PASS live idle process superseded, old writes refused, checkpoint and managed work preserved, worker role isolated")

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--bin",type=Path,required=True)
    check(p.parse_args().bin.resolve())
