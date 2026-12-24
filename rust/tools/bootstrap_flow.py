"""Exercise two genuinely separate portable processes, empty homes, no SSH and no CLI."""
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import tempfile
import time
from dashboard_flow import browser_api, executable


@contextmanager
def pc(root, binaries, name):
    home = root / name
    home.mkdir(exist_ok=True)
    app = home/"app"
    app.mkdir(exist_ok=True)
    empty = home/"empty"
    empty.mkdir(exist_ok=True)
    target = executable(app, "crew-dashboard")
    if not target.exists():
        shutil.copy2(executable(binaries,"crew-dashboard"),target)
    env = {k:os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT") if k in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home), APPDATA=str(home),
               PATH=str(empty), COMPUTERNAME=name, TMP=str(home), TEMP=str(home), TMPDIR=str(home))
    with browser_api(app,home/"desk.db",home/"slots.db",env=env) as api:
        yield api


def post(api, action, status=200, **fields):
    return api(dict(action=action, **fields), status, path="/api/pair")


def wait(api,phase,*,device=False,timeout=55):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        result=api(path="/api/pair")
        if result["phase"]==phase and (not device or result.get("device")):
            return result
        if result["phase"] in ("error","expired","rejected") and phase!="idle":
            raise AssertionError(("unexpected",result["phase"],"wanted",phase))
        time.sleep(0.12)
    raise AssertionError((phase,result["phase"],device))


def check(folder):
    with tempfile.TemporaryDirectory(prefix="pc-bootstrap-") as td:
        root=Path(td)
        with pc(root,folder,"Lead") as lead, pc(root,folder,"Guest") as guest:
            a,b=[api(path="/api/environment") for api in (lead,guest)]
            assert a["id"]!=b["id"] and a["arch"] and b["os"]
            for env in (a,b):
                assert env["interfaces"] and env["tools"]
                # Unix may have standard system paths even with an empty PATH.
                if os.name=="nt":
                    assert not any(t["installed"] for t in env["tools"])
            assert not guest(path="/api/devices")["hosts"]
            assert not lead(path="/api/pair")["history"]
            print("PASS standalone PCs, isolated identities, no account or SSH setup",flush=True)
            lead({"action":"invite","ip":"127.0.0.1"},403,"null","/api/pair")
            post(lead,"invite",409,ip="0.0.0.0")
            post(guest,"join",409,code="not-an-invitation")
            for approve in (False,True):
                code=post(lead,"invite",ip="127.0.0.1")["code"]
                assert code not in str(lead(path="/api/pair"))
                post(guest,"join",code=code)
                pending=wait(lead,"pending")
                assert pending["peer"]["id"]==b["id"] and "device" not in pending
                assert not pending["history"]
                post(lead,"decide",409,request="stale",approve=True)
                post(lead,"decide",request=pending["request"],approve=approve)
                if not approve:
                    wait(guest,"rejected")
                    assert not lead(path="/api/pair")["history"]
                    post(lead,"stop")
                    post(guest,"stop")
            print("PASS consent, rejection, expired decision, no pre-approval inventory",flush=True)
            report=wait(lead,"linked",device=True)
            assert report["device"]["id"]==b["id"]
            assert report["device"]["tools"] and not report["device"]["providers"]
            assert all(set(s)=={"driver","state"} for s in report["device"]["sessions"])
            assert not lead()["slots"] and not lead(path="/api/devices")["devices"]
            assert len(report["history"])==1 and "device" not in guest(path="/api/pair")
            post(lead,"forget",409,id=b["id"])
            post(lead,"stop")
            post(guest,"stop")
            assert "device" not in wait(lead,"idle")
            print("PASS encrypted readback, no executable slot, disconnect",flush=True)
        with pc(root,folder,"Lead") as lead:
            assert lead(path="/api/environment")["id"]==a["id"]
            status=wait(lead,"idle")
            assert len(status["history"])==1 and "device" not in status
            assert set(status["history"][0])=={"id","name","os","arch","updated"}
            post(lead,"forget",id=b["id"])
            assert not lead(path="/api/pair")["history"]
            print("PASS restart, no silent trust, forget",flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--bin",type=Path,default=Path("target/release"))
    check(parser.parse_args().bin.resolve())
