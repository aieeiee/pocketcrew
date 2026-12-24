"""Multi-process regression for PocketCrew issue 9. Never touches a real project or account."""
import argparse
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4
from dashboard_flow import browser_api
from handoff_flow import chat


def payload(tool, **values):
    return dict(tool=tool, request_id=uuid4().hex, id=1, **values)


def check(folder):
    if not __debug__:
        raise RuntimeError("Run without -O")
    with tempfile.TemporaryDirectory(prefix="crew-inbox-") as data:
        root = Path(data).resolve()
        desk, slots = root/"desk.db", root/"slots.db"
        path = "/api/inbox"
        with browser_api(folder,desk,slots) as first:
            assert first(path=path)==dict(project_id=None,decisions=[],outputs=[],requests=[])
            assert not desk.exists()
        with chat(folder,root,"lead",ttl=300) as lead, chat(folder,root,"spare",ttl=300) as spare, \
            chat(folder,root,"worker","worker",ttl=300) as worker, \
            browser_api(folder,desk,slots) as first, browser_api(folder,desk,slots) as second:
            epoch = lead.call("status")["epoch"]
            lead.call("task_add",epoch=epoch,title="시안 선택",scope="design",acceptance="변경 기록")
            lead.call("task_add",epoch=epoch,title="추가 업무",scope="separate",acceptance="격리")
            job = dict(id=1, epoch=epoch)
            ask = lambda question, **args: lead.call("decision_ask",question=question,**job,**args)
            a,b=ask("시안 A와 B"),ask("예산 10만원")
            assert (a["decision_id"],b["decision_id"])==(1,2)
            assert len([d for d in first(path=path)["decisions"] if d["status"]=="open"])==2
            worker.call("decision_ask",id=1,lease=1,question="unauthorized",fail=True)
            spare.call("decision_ask",**job,question="inactive",fail=True)
            lead.call("decision_resolve",id=1,decision_id=1,action="approved",fail=True)
            c=ask("시안 A와 C",supersedes_id=1)
            assert c["decision_id"]==3
            approval=payload("decision_resolve",decision_id=1,action="approved")
            first(approval,409,path=path)
            first({**approval,"decision_id":2},403,"null",path=path)
            first({**approval,"decision_id":2,"id":2},409,path=path)
            first(payload("output_submit",body="wrong role"),400,path=path)
            assert [d["status"] for d in second(path=path)["decisions"]]==["superseded","open","open"]
            assert lead.call("status")["decisions"]["count"]==2
            print("PASS unrelated questions retained, replacement explicit, stale and cross-task cards refused, role/origin enforced")
            def resolve(api):
                return api(payload("decision_resolve",decision_id=2,action="approved",answer="상한 유지"), (200,409),path=path)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(resolve,[first,second]))
            assert sum(r.get("status")=="approved" for r in results)==1 and sum(r.get("error")=="conflict" for r in results)==1
            with sqlite3.connect(desk) as db:
                assert db.execute("select count(*) from audit where tool='decision_resolve'").fetchone()[0]==1
            db.close()
            print("PASS simultaneous owners on two dashboard processes produced exactly one approval and one conflict")
            req=first(payload("output_request"),path=path)
            assert req["kind"]=="output_request" and req["status"]=="requested"
            assert req==second(payload("output_request"),path=path)==lead.call("output_request",**job)
            second(payload("output_request",supersedes_id=req["followup_job_id"]),409,path=path)
            project=first(path=path)["project_id"]
            assert len(project)==32 and identified(second(path=path),project,req)
            with browser_api(folder,desk,slots) as reopened:
                assert identified(reopened(path=path),project,req)
            assert lead.call("inbox")["requests"]==[req]
            print("PASS pending output request survives restart, no fabricated receipt and no duplicate within six hours")
            claimed=worker.call("task_claim")
            args=dict(id=1,lease=claimed["lease"],followup_job_id=req["followup_job_id"])
            worker.call("output_progress",**args,action="received")
            worker.call("output_progress",**args,action="started")
            worker.call("output_progress",**args,action="received",fail=True)
            v=worker.call("output_submit",**args,body="초안\n<main> & 1")
            assert v["followup_job_id"]==req["followup_job_id"]
            v_approval=ask("첫 번째 결과물 승인",version_id=v["version_id"])
            for i in range(2,10):
                lead.call("output_submit",**job,body=f"revision {i}")
            worker.call("task_report",id=1,lease=args["lease"],outcome="ready",evidence="작업자 최종 제출")
            worker.call("output_submit",**args,body="expired",fail=True)
            assert first(payload("decision_resolve",decision_id=v_approval["decision_id"],action="approved"),path=path)["version_id"]==v["version_id"]
            view=second(path=path)
            assert [e["status"] for e in view["requests"][0]["history"]]==["requested","received","started","submitted","approved"]
            assert len(view["outputs"])==10 and view["outputs"][0]==v and view["outputs"][-1]["body"]=="작업자 최종 제출"
            assert all("body" not in item for item in lead.call("inbox")["outputs"])
            assert "초안" not in str(first())
            assert lead.call("inbox",id=1)["outputs"]==view["outputs"] and lead.call("inbox",id=2)["outputs"]==[]
            lead.call("lead_release",epoch=epoch)
            assert spare.call("status")["mine"]
            assert spare.call("inbox",id=1)["decisions"]==view["decisions"]
            print("PASS 10 complete immutable versions, exact approval and progress history retained through handoff; overview omits bodies")


def identified(row,project,req):
    return row["project_id"]==project and row["requests"]==[req]


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin",type=Path,required=True)
    check(parser.parse_args().bin.resolve())
