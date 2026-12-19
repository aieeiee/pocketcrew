"""Test the packaged local dashboard, provider numbering and project isolation without agent logins."""
import argparse
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4


def executable(folder, name):
    return folder / (name + (".exe" if os.name == "nt" else ""))


def rpc(folder, desk, registry, calls, role="lead", actor="test"):
    messages = [{"jsonrpc":"2.0","id":1,"method":"initialize",
                 "params":{"protocolVersion":"2025-06-18"}}]
    for i, (name, args) in enumerate(calls, start=2):
        messages.append({"jsonrpc":"2.0","id":i,"method":"tools/call",
                         "params":{"name":name, "arguments":args}})
    proc = subprocess.run([executable(folder,"crew-mcp"),"--db",desk,"--slots",registry,
                           "--role",role,"--actor",actor], capture_output=True, check=True,
                          input=b"".join((json.dumps(msg)+"\n").encode() for msg in messages), timeout=15)
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    assert len(replies)==len(messages)
    assert replies[0]["result"]["serverInfo"]["name"]=="pocketcrew"
    results = []
    for item in replies[1:]:
        if "error" in item:
            results.append(item["error"]["code"])
        else:
            assert not item["result"]["isError"],item
            results.append(json.loads(item["result"]["content"][0]["text"]))
    return results


@contextmanager
def browser_api(folder, desk, registry, *, env=None):
    proc = subprocess.Popen([executable(folder,"crew-dashboard"),"--db",desk,
                             "--slots",registry,"--port","0"], stdout=subprocess.PIPE, env=env,
                            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    try:
        address = urlsplit(proc.stdout.readline().decode().split()[-1])
        assert address.hostname=="127.0.0.1"
        origin = "http://"+address.netloc

        def api(body=None, code=200, origin_header=origin, path=None):
            conn=http.client.HTTPConnection(address.hostname,address.port,timeout=50)
            try:
                post=body is not None
                conn.request("POST" if post else "GET", path or ("/api/slots" if post else "/api/overview"),
                             json.dumps(body) if post else None,
                             {"Origin":origin_header, "Content-Type":"application/json",
                              "X-PocketCrew":"dashboard"})
                response=conn.getresponse()
                assert response.status in (code if isinstance(code, tuple) else (code,)), (response.status,code)
                return json.loads(response.read())
            finally:
                conn.close()
        api.origin = origin
        yield api
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=6)
        proc.stdout.close()


def exercise(folder, root):
    desk_a,desk_b,shared = (root / file for file in ("one.db","two.db","shared.db"))
    with browser_api(folder,desk_a,shared) as api:
        assert api()=={"slots":[],"project":None,"project_unavailable":False}
        assert not desk_a.exists()
        request={"provider":"A","request_id":uuid4().hex}
        api({**request,"role":"lead"},400)
        api({**request,"number":5},400)
        api(request,403,"null")
        assert not api()["slots"]
        assert api(request)==api(request)
        assert api({"provider":"B","label":"x","request_id":uuid4().hex})["slot"]["number"]==1
        api({"provider":"b","label":"X","request_id":uuid4().hex},409)
        for provider in ("a","임시 도구","B","A"):
            api({"provider":provider,"request_id":uuid4().hex})
        rows=api()["slots"]
        assert all(set(row)=={"provider","number","label"} for row in rows)
        assert [(row["provider"],row["number"]) for row in rows]==[
            ("A",1),("B",1),("A",2),("임시 도구",1),("B",2),("A",3)]
        assert not desk_a.exists()
        print("PASS empty registry, explicit only, idempotency, numbering, no initial assignments")
        calls=[("slots",{}),("lead_acquire",{"expected_epoch":0,"request_id":"start"}),
               ("task_add",{"epoch":1,"scope":"sample","title":"private test","acceptance":"NO_EXPORT","request_id":"first"})]
        reply=rpc(folder,desk_a,shared,calls)
        assert reply[0]=={"slots":rows}
        assert rpc(folder,desk_b,shared,[("slots",{}),("tasks",{})])[0]==reply[0]
        assert rpc(folder,desk_b,shared,[("slots",{})],role="worker")==[-32602]
        assert rpc(folder,desk_b,shared,[("slot_register",{})])==[-32602]
        before=desk_a.read_bytes()
        data=api()
        assert data["project"]["tasks"][0]["title"]=="private test"
        assert data["project"]["tasks"][0]["worker"] is None
        assert data["slots"]==rows and "NO_EXPORT" not in str(data)
        assert desk_a.read_bytes()==before
        print("PASS lead reads same inventory, no worker/lead registration via MCP, read-only project view")
    with browser_api(folder,desk_b,shared) as api:
        state=api()
        assert state["slots"]==rows and state["project"]["tasks"]==[]
        assert api({"provider":"a","request_id":uuid4().hex})["slot"]["number"]==4
        print("PASS server restart, shared registry, isolated projects, retained provider counters")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--bin",type=Path,default=Path("target/release"))
    args=parser.parse_args()
    if not __debug__:
        raise RuntimeError("Run without -O")
    with tempfile.TemporaryDirectory(prefix="pocketcrew-case-") as temp:
        exercise(args.bin.resolve(),Path(temp))
