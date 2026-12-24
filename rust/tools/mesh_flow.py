"""Black-box test of consent, concurrent SSH-free jobs, restart and local revocation."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import tempfile
import time
from bootstrap_flow import pc, post, wait


def view(api):
    return api(path="/api/pair")


def until(api, predicate, seconds=65):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        data = view(api)
        if predicate(data):
            return data
        time.sleep(.3)
    raise AssertionError((data["phase"], [(p["role"], p["online"]) for p in data["peers"]],
                          [(j["driver"],j["state"]) for j in data["jobs"]]))


def connected(n):
    return lambda data: len(data["peers"])==n and all(p["online"] for p in data["peers"])


def enroll(lead, guest):
    ident = guest(path="/api/environment")["id"]
    code = post(lead, "invite", ip="127.0.0.1")["code"]
    post(guest, "join", code=code, remember=True)
    pending = wait(lead, "pending")
    assert pending["remember"] and pending["peer"]["id"] == ident
    assert not view(guest)["peers"]
    post(lead, "decide", request=pending["request"], approve=True, remember=True)
    until(guest,connected(1))
    return ident


def run(lead, ids):
    tickets = []
    for peer in ids:
        result = post(lead, "enqueue", id=peer, driver="diagnostic",prompt="")
        tickets.append(result["job"]["id"])
    state = until(lead,lambda s:sum(j["id"] in tickets and j["state"]=="done" for j in s["jobs"])==len(ids))
    assert {j["peer"] for j in state["jobs"] if j["id"] in tickets and j["output"]}==set(ids)
    return tickets


def check(folder):
    with tempfile.TemporaryDirectory(prefix="crew-mesh-") as td:
        root=Path(td)
        with ExitStack() as stack:
            lead,a,b=[stack.enter_context(pc(root,folder,name)) for name in ("Desk","Alpha","Beta")]
            assert not view(lead)["peers"]
            assert view(a)["startup"] in (False,None)
            token=post(lead,"invite",ip="127.0.0.1")["code"]
            post(a,"join",code=token,remember=True)
            request=wait(lead,"pending")["request"]
            post(lead,"decide",request=request,approve=False)
            wait(a,"rejected")
            assert not view(a)["peers"] and not view(lead)["peers"]
            for api in (lead,a):post(api,"stop")
            ids=[enroll(lead,a),enroll(lead,b)]
            ready=until(lead,connected(2))
            assert not any(k in str(ready) for k in ("secret", "pc1:", "private_key"))
            assert not view(a)["permissions"]
            print("PASS declined registration, two independent enrolled devices",flush=True)
            post(lead,"enqueue",409,id=ids[0],driver="codex",prompt="no grant")
            post(lead,"enqueue",409,id=ids[0],driver="shell",prompt="unsupported")
            post(lead,"authorize",409,id=ids[1],driver="codex")
            post(a,"enqueue",409,id=lead(path="/api/environment")["id"],driver="diagnostic",prompt="")
            before=run(lead,ids)
            print("PASS role and permission denial, two concurrent diagnostics",flush=True)
        with pc(root,folder,"Beta") as b,pc(root,folder,"Alpha") as a,pc(root,folder,"Desk") as lead:
            restored=until(lead,connected(2))
            assert {p["id"] for p in restored["peers"]}==set(ids)
            assert sorted(j["id"] for j in restored["jobs"])==sorted(before)
            run(lead,ids)
            print("PASS restart in reverse order and workers after reconnect",flush=True)
            from handoff_flow import chat
            with chat(folder,root/"Desk","primary",ttl=180) as lead_chat, chat(folder,root/"Desk","other",ttl=180) as other:
                status=lead_chat.call("status")
                assert status["mine"]
                args=dict(epoch=status["epoch"],device=ids[1],driver="diagnostic",request_id="test-job")
                other.call("peer_job",fail=True,**args)
                lead_chat.call("peer_job",fail=True,**dict(args,epoch=status["epoch"]+1))
                response=lead_chat.call("peer_job",**args)
                until(lead,lambda d:any(j["id"]==response["id"] and j["state"]=="done" for j in d["jobs"]))
                replay=lead_chat.call("peer_job",**args)
                assert replay["id"]==response["id"] and replay["state"]=="done" and replay["output"]
                lead_chat.call("peer_job",fail=True,**dict(args,device=ids[0]))
                assert len(view(lead)["jobs"])==5
                print("PASS MCP leader fencing, idempotent assignment and readback",flush=True)
            post(lead,"revoke",id=ids[0])
            until(a,lambda s:all(not p["online"] for p in s["peers"]))
            post(lead,"enqueue",409,id=ids[0],driver="diagnostic",prompt="")
            run(lead,ids[1:])
        with pc(root,folder,"Desk") as lead,pc(root,folder,"Alpha") as a:
            assert [p["id"] for p in view(lead)["peers"]]==ids[1:]
            assert all(not p["online"] for p in view(a)["peers"])
            print("PASS permanent revocation, unaffected sibling",flush=True)


if __name__=="__main__":
    args=argparse.ArgumentParser()
    args.add_argument("--bin",type=Path,required=True)
    check(args.parse_args().bin.resolve())

