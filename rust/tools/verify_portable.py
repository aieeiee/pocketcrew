"""Validate the packaged payload. All test data goes into disposable, isolated directories."""
import argparse
import json
import os
import shutil
import subprocess as sp
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path
from package_portable import BASE, PROGRAMS, WINDOWS, EXTRA, digest, manifest, windows_files
from handoff_flow import Chat

HIDDEN=getattr(sp,"CREATE_NO_WINDOW",0)


def archives(root):
    files=windows_files(BASE/"target"/"release")
    nodes={}
    for platform in ("macos-arm64","linux-x64"):
        key="nodes/"+platform+"/crew-run"
        with tarfile.open(root.with_name(root.name+"-"+platform+".tar.gz"),"r:gz") as a:
            nodes[key]=a.extractfile(root.name+"/crew-run").read()
        nodes[key+".sha256"]=digest(nodes[key]).encode()
    files.update(nodes)
    files["SHA256SUMS"]=manifest(files)
    assert set(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())==set(files), "Unexpected profile, file, or missing program"
    assert all(not (root/f).is_symlink() and (root/f).read_bytes()==data for f,data in files.items())
    assert not (root/"data").exists()
    zpath=root.with_name(root.name+"-win-x64.zip")
    with zipfile.ZipFile(zpath) as z:
        assert len(z.namelist())==len(files) and z.testzip() is None
        for key,data in files.items():
            assert z.read(root.name+"/"+key)==data
    for platform in ["macos-arm64","linux-x64"]:
        archive = root.with_name(root.name+"-"+platform+".tar.gz")
        with tarfile.open(archive,"r:gz") as z:
            entries=z.getmembers()
            expected=set(PROGRAMS+EXTRA+("SHA256SUMS",))|set(nodes)
            assert len(entries)==len(expected)
            assert all(m.isfile() and m.name.startswith(root.name+"/") for m in entries)
            bodies={m.name.split("/",1)[1]:z.extractfile(m).read() for m in entries}
            assert set(bodies)==expected
            assert bodies.pop("SHA256SUMS")==manifest(bodies)
            for key in (*EXTRA,*nodes):
                assert bodies[key]==files[key]
            for name in PROGRAMS:
                assert z.getmember(root.name+"/"+name).mode & 0o111 == 0o111
                if platform.startswith("linux"):
                    assert bodies[name]==(BASE/"target/x86_64-unknown-linux-gnu/release"/name).read_bytes()
                else:
                    assert bodies[name][:8]==bytes.fromhex("cffaedfe0c000001")
        print("PASS",platform,digest(archive.read_bytes()),flush=True)
    print("PASS Empty Windows release, isolated platform payloads, archive hashes and executable permissions",flush=True)
    return zpath


def verify_mcp(cfg,expected,actor):
    assert Path(cfg["command"]).resolve()==(expected/"crew-mcp.exe").resolve()
    assert "--auto-lead" in cfg["args"]
    with sp.Popen([cfg["command"],*cfg["args"]],stdin=sp.PIPE,stdout=sp.PIPE,creationflags=HIDDEN) as proc:
        try:
            agent=Chat(proc)
            view=agent.call("status")
            assert view["mine"] and view["leader"]==actor and view["counts"]=={}
            agent.call("lead_release",epoch=view["epoch"])
        finally:
            proc.stdin.close()
            proc.wait(8)


def entry(folder):
    exe=folder/"crew-run.exe"
    def cmd(*args,fail=False):
        r=sp.run([exe,*args],capture_output=True,cwd=folder,timeout=20,creationflags=HIDDEN)
        assert (r.returncode!=0)==fail, (args,r.returncode,r.stderr[-220:])
        return r.stdout
    assert json.loads(cmd("list"))["slots"]==[]
    assert not (folder/"data/slots.db").exists()
    cmd("mcp-config","--actor"," bad ",fail=True)
    cmd("mcp-config","--actor","lead","--db","relative.db",fail=True)
    # Worker-first boot must create the same empty desk as the chat, without a provider.
    with sp.Popen([exe,"watch","--config",folder/"policy.example.json"],stderr=sp.PIPE,stdout=sp.PIPE,
                  creationflags=HIDDEN,cwd=folder) as watcher:
        try:
            assert b"ready for approved dispatches" in watcher.stderr.readline()
            assert watcher.poll() is None
            cfg=json.loads(cmd("mcp-config","--actor","alpha"))["mcpServers"]["pocketcrew"]
            verify_mcp(cfg,folder,"alpha")
        finally:
            if watcher.poll() is None:
                watcher.terminate()
            watcher.wait(10)
    cfg=tomllib.loads(cmd("mcp-config","--actor","beta","--format","toml").decode())["mcp_servers"]["pocketcrew"]
    verify_mcp(cfg,folder,"beta")
    assert json.loads(cmd("once"))["waiting"]==0
    for name,idx in [("custom",1),("other",1),("custom",2)]:
        assert json.loads(cmd("register","--provider",name))["number"]==idx
    assert json.loads(cmd("list"))["connections"]==[]
    cmd("bind","--provider","custom","--number","1","--driver","unknown",fail=True)
    cmd("bind","--provider","custom","--number","1","--driver","agy","--ssh","-invalid",fail=True)
    assert json.loads(cmd("list"))["connections"]==[]
    env=os.environ.copy()
    for key in ["CREW_REPO","CREW_BASE","CREW_SLOTS"]:
        env.pop(key,None)
    shell=Path(os.environ["SYSTEMROOT"])/"System32/WindowsPowerShell/v1.0/powershell.exe"
    sp.run([shell,"-NoProfile","-NonInteractive","-File",folder/"Make-Examples.ps1",
            "-Actor","example","-Role","lead"],cwd=folder,env=env,check=True,timeout=20,creationflags=HIDDEN)
    generated=folder/"examples"/"lead-example"
    from_json=json.loads(generated.with_suffix(".json").read_text(encoding="utf8"))["mcpServers"]["pocketcrew"]
    from_toml=tomllib.loads(generated.with_suffix(".toml").read_text(encoding="utf8"))["mcp_servers"]["pocketcrew"]
    assert from_json==from_toml
    verify_mcp(from_toml,folder,"example")
    print("PASS Native startup, worker-first boot, host-generated JSON/TOML, Windows PowerShell 5.1 examples and per-provider numbering",flush=True)


def verify(root):
    archive=archives(root)
    for name in ("CREW_REPO","CREW_BASE","CREW_SLOTS","CREW_REMOTE_BIN"):
        os.environ.pop(name,None)
    with tempfile.TemporaryDirectory(prefix="crew portable ") as temp:
        with zipfile.ZipFile(archive) as z:
            z.extractall(temp)
        folder=Path(temp).resolve()/root.name
        entry(folder)
        for test in ["bootstrap_flow","mesh_flow","mesh_provider_flow","dashboard_flow","registration_flow","handoff_flow","inbox_flow","mcp_flow","runner_flow"]:
            sp.run([sys.executable,"-B",BASE/"tools"/(test+".py"),"--bin",folder],check=True,timeout=300 if test.startswith("mesh_") else 190)
            print("PASS",test,flush=True)
    assert not (root/"data").exists()
    print("PASS verification complete, release state remains empty",flush=True)


if __name__=="__main__":
    if not __debug__:
        raise RuntimeError("Run without -O")
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin",required=True,type=Path)
    verify(parser.parse_args().bin.resolve())
