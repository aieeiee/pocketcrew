"""Offline provider adapters on a persisted direct link. No user CLI or model calls."""
import argparse
from pathlib import Path
import os, tempfile, subprocess, shutil
from dashboard_flow import browser_api, executable
from mesh_flow import pc, enroll, until, connected, post, view


def check(folder):
    with tempfile.TemporaryDirectory(prefix="pc-remote-") as td:
        root=Path(td)
        for name in ["home","trace","bin","temp"]:
            (root/name).mkdir()
        source=Path(__file__).resolve().parent/"fixtures"/"provider_cli.rs"
        exe=executable(root/"bin","codex")
        subprocess.run(["rustc","--edition","2024",source,"-o",exe],check=True,timeout=80,cwd=root)
        shutil.copy2(exe,executable(root/"bin","agy"))
        env={k:os.environ[k] for k in ("SYSTEMROOT","WINDIR","SYSTEMDRIVE","COMSPEC","PATHEXT") if k in os.environ}
        home=str(root/"home")
        temp=str(root/"temp")
        env.update(PATH=str(root/"bin"),HOME=home,USERPROFILE=home,APPDATA=home,LOCALAPPDATA=home,
                   CODEX_HOME=home,TMP=temp,TEMP=temp,TMPDIR=temp,COMPUTERNAME="TestWorker")
        for driver in ("codex","agy"):
            (root/(driver+".weekly")).write_text("89",encoding="ascii")
        with pc(root,folder,"TestLeader") as lead, browser_api(folder,root/"desk.db",root/"slots.db",env=env) as guest:
            worker=enroll(lead,guest)
            until(lead,connected(1))
            local=lead(path="/api/environment")["id"]
            def grant(driver):
                post(guest,"authorize",id=local,driver=driver)
                until(lead,lambda s:(s["peers"][0].get("driver") or "")==driver)
            def request(driver,expected):
                job=post(lead,"enqueue",id=worker,driver=driver,prompt="offline response test")["job"]["id"]
                done=until(lead,lambda s:any(j["id"]==job and j["state"] in ("failed","done") for j in s["jobs"]))
                result=next(j for j in done["jobs"] if j["id"]==job)
                assert result["state"]==expected,(driver,result["state"],result["output"][:55])
                if expected=="done":assert "Synthetic answer" in result["output"]
            for driver in ("agy","codex"):
                grant(driver)
                request(driver,"done")
                (root/(driver+".weekly")).write_text("0",encoding="ascii")
                request(driver,"failed")
                (root/(driver+".weekly")).write_text("87",encoding="ascii")
                print("PASS",driver,"authorized text worker and depleted quota",flush=True)
            (root/"changed-login").touch()
            request("codex","failed")
            grant("")
            post(lead,"enqueue",409,id=worker,driver="codex",prompt="must be refused")
            assert len(list((root/"trace").glob("*.turn")))==2
            print("PASS login drift, permission revoked, two synthetic turns only",flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--bin",type=Path,required=True)
    check(parser.parse_args().bin.resolve())

