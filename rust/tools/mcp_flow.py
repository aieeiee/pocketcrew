"""Exercise independent stdio MCP processes against one disposable SQLite file."""
import argparse
import asyncio
from contextlib import AsyncExitStack
from itertools import count
import json
import os
from pathlib import Path
import subprocess
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ids = count(1)


async def exercise(folder, bindir, pressure):
    db = folder / "trial.db"
    env = {k: v for k, v in os.environ.items() if k in ("CREW_REPO", "CREW_BASE", "PATH", "SystemRoot", "SYSTEMROOT", "TEMP", "TMP", "LOCALAPPDATA")}
    suffix = ".exe" if os.name == "nt" else ""
    def owner(*args):
        return json.loads(subprocess.check_output([bindir / ("crew-owner"+suffix), db, *args]))

    async def connect(stack, name, role="lead", ttl=300):
        cfg = StdioServerParameters(command=str(bindir / ("crew-mcp"+suffix)),
              args=["--db",str(db),"--actor",name,"--role",role,"--ttl",str(ttl)],env=env)
        streams = await stack.enter_async_context(stdio_client(cfg))
        client = await stack.enter_async_context(ClientSession(*streams))
        await client.initialize()
        return client

    async def read(client, tool, **data):
        reply = await client.call_tool(tool, data)
        assert not reply.is_error, reply
        return json.loads(reply.content[0].text)

    async def write(client, tool, fail=False, **data):
        data.setdefault("request_id", f"m-{next(ids)}")
        reply = await client.call_tool(tool, data)
        assert bool(reply.is_error) == fail, (tool,reply)
        return reply.content[0].text if fail else json.loads(reply.content[0].text)

    async with AsyncExitStack() as stack:
        a = await connect(stack, "lead-A")
        b = await connect(stack, "lead-B")
        w = await connect(stack, "dev-A","worker")
        v = await connect(stack, "qa-B","worker")
        assert "lead_acquire" not in {t.name for t in (await w.list_tools()).tools}
        assert "owner_revoke" not in {t.name for t in (await b.list_tools()).tools}
        if pressure:
            view = await read(a, "pressure")
            assert len(view["items"]) <= 5
            print(json.dumps({k:v for k,v in view.items() if k!="items"}))
        assert (await write(a,"lead_acquire",expected_epoch=0))["epoch"] == 1
        await write(b,"lead_acquire",expected_epoch=1,fail=True)
        await write(a,"checkpoint",epoch=1,summary="baseline verified",next="review evidence")
        task=dict(epoch=1,title="isolated test",scope="QA-000",acceptance="two pieces of evidence",request_id="add")
        assert (await write(a,"task_add",**task))["id"] == 1
        assert (await write(a,"task_add",**task))["replayed"]
        await write(a,"task_add",fail=True,**dict(task,title="changed"))
        await write(a,"task_add",fail=True,**dict(task,request_id="duplicate-scope"))
        claims = await asyncio.gather(write(w,"task_claim"),write(v,"task_claim"))
        assert sum(item is not None for item in claims) == 1
        if not claims[0]:
            w,v = v,w
        active = next(item for item in claims if item)
        print("PASS roles, request replay, scope exclusion and concurrent claims")
        assert not owner("revoke","1","user requested takeover")["active"]
        await write(a,"lead_acquire",expected_epoch=2,fail=True)
        assert (await write(b,"lead_acquire",expected_epoch=2))["epoch"] == 3
        await write(a,"lead_renew",epoch=1,fail=True)
        await write(a,"checkpoint",epoch=3,summary="late",next="overwrite",fail=True)
        assert (await read(b,"status"))["checkpoint"]["next"] == "review evidence"
        await write(w,"task_report",id=1,lease=active["lease"],outcome="ready",evidence="trial 1")
        assert await write(w,"task_claim") is None
        review=await write(v,"task_claim")
        assert review["status"]=="reviewing" and review["evidence"]=="trial 1"
        await write(v,"task_review",id=1,lease=review["lease"],accept=True,evidence="trial 2")
        assert (await read(b,"task_get",id=1))["status"] == "done"
        print("PASS live old leader fenced, existing worker survives takeover, independent review")
        for i in range(7):
            t = await write(b,"task_add",epoch=3,title=f"case {i}",scope=f"Q-{i}",acceptance="receipt")
            job = await write(w,"task_claim")
            await write(w,"task_report",id=t["id"],lease=job["lease"],outcome="blocked",evidence="waiting")
        state=await read(b,"status")
        assert state["counts"]=={"done":1,"blocked":7} and len(state["exceptions"])==5
        assert (await read(b,"events"))["next_offset"]==10
        await write(b,"lead_release",epoch=3)
        print("PASS bounded inbox, journal pagination and clean release")

    async with AsyncExitStack() as stack:
        old=await connect(stack,"idle",ttl=5)
        new=await connect(stack,"new")
        worker=await connect(stack,"stalled","worker",5)
        assert (await read(new,"status"))["counts"]==state["counts"]
        await write(old,"lead_acquire",expected_epoch=3)
        await write(old,"task_decide",epoch=4,id=2,lease=1,decision="retry",reason="no side effects")
        job=await write(worker,"task_claim")
        await asyncio.sleep(5.2)
        await write(new,"lead_acquire",expected_epoch=4)
        await write(old,"lead_release",epoch=4,fail=True)
        await write(worker,"task_report",id=2,lease=job["lease"],outcome="ready",evidence="late",fail=True)
        assert await write(worker,"task_claim") is None
        assert (await read(new,"task_get",id=2))["status"]=="expired"
        assert (await read(new,"status"))["epoch"]==5
        print("PASS full restart, unattended lease expiry with old process alive, late result rejected")
    assert owner("status")["epoch"]==5


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path, default=Path(__file__).resolve().parents[1] / "target/debug")
    parser.add_argument("--pressure", action="store_true")
    args=parser.parse_args()
    if not __debug__:
        raise RuntimeError("run without -O")
    with tempfile.TemporaryDirectory(prefix="crew-trial-") as folder:
        asyncio.run(exercise(Path(folder),args.bin.resolve(),args.pressure))
