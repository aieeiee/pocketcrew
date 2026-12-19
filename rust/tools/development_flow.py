import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from relay_flow import Trial, connect, exe, fixture


@contextmanager
def service(binary, config, mode, root):
    with subprocess.Popen([binary, config, "service", mode], cwd=root,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        try:
            yield proc
        finally:
            proc.terminate()
            proc.wait(10)


def check(os_name, compiler, host=None):
    script = ("import pathlib,os,subprocess,sys;"
              "assert pathlib.Path('.git/HEAD').read_text().strip()==os.environ['CREW_CANDIDATE'];"
              "subprocess.run([sys.argv[1],'--test','main.rs','-o','suite.exe'],check=True);"
              "subprocess.run([str(pathlib.Path('suite.exe').resolve())],check=True)")
    return dict(host=host, os=os_name, command=["python3" if host else sys.executable,
                                              "-I", "-B", "-c", script, compiler], timeout=50)


def exercise(folder, options, guest=None):
    harness = fixture()
    with tempfile.TemporaryDirectory(prefix="development-") as tmp:
        base = Path(tmp).resolve()
        trial = Trial(base, folder)
        for marker in ["relay-fixture", "development-fixture"]:
            (base / marker).touch()
        for driver in ["agy", "codex"]:
            (base / f"{driver}.weekly").write_text("90")
        state = base / "state"
        state.mkdir()
        root = trial.repo
        git = trial.git
        git("init", "-b", "source")
        expected = 0 if options.scenario == "build-fails" else 42
        (root / "main.rs").write_text("mod logic; #[test] fn verify(){assert_eq!(logic::result()," + str(expected) + ");}")
        (root / "logic.rs").write_text("pub fn result() -> u32 { 0 }")
        git("add", "logic.rs", "main.rs")
        git("commit", "-m", "initial")
        head = git("rev-parse", "HEAD")
        (root / "logic.rs").write_text("preserve staged")
        git("add", "logic.rs")
        (root / "logic.rs").write_text("preserve working copy")
        (root / "untracked.txt").write_text("preserve untracked")
        original = git("status", "--porcelain")
        config = state / "profiles.json"
        registry = state / "slots.db"
        policy = state / "policy.json"
        config.write_text(json.dumps(dict(roots=[dict(root=str(root), development=str(policy))],
                                          registry=str(registry))))
        local_os = dict(win32="windows", darwin="macos", linux="linux")[sys.platform]
        rustc = subprocess.check_output(["rustup", "which", "rustc"], text=True).strip()
        checks = [check(local_os, rustc)]
        if options.mac_host:
            assert options.mac_rustc and os.getenv("CREW_REMOTE_BIN")
            checks.append(check("macos", options.mac_rustc, options.mac_host))
        peers = ["e"*32, "d"*32]
        policy.write_text(json.dumps(dict(repository=str(root), files=["logic.rs"], peers=peers,
                                          workers=2, checks=checks, timeout=40)))
        t = int(time.time())-1
        for i, (driver, email, pool) in enumerate([("codex", "first", "*"), ("agy", "second", "Gemini Models")]):
            account = hashlib.sha256(f"pocketcrew-identity-v1\0{driver}\0{email}@example.invalid".encode()).hexdigest()
            device = dict(device=f"worker{i}", name=["client", "review"][i], at=t)
            user = dict(driver=driver, profile="default", identity=account, state="in",
                        windows=[dict(pool=pool, name="weekly", remaining=.9, reset=t+500)])
            for action, row in [("ingest", dict(device, os="linux", peer=peers[i], rows=[user])),
                                ("capacity", dict(device, cpu_percent=10+i, memory_mib=6000,
                                                  disk_mib=12000, commit_mib=None))]:
                subprocess.run([exe(folder, "crew-accounts"), action, registry],
                               input=json.dumps(row).encode(), check=True, capture_output=True)
        binary = exe(folder, "crew-project")

        def run(mode):
            return json.loads(subprocess.check_output([binary, config, "service", mode], cwd=root, timeout=130))

        assert run("develop-init")["integration"] == head
        assert run("develop-init")["integration"] == head
        trial.command("once")
        if guest:
            trial.env.update(CREW_FIXTURE_LISTEN=guest.address, CREW_ALLOW_OVERLAY="1")
        with subprocess.Popen([harness, "--ignored", "--exact",
                               "pairing::saved::tests::relay_fixture", "--nocapture"],
                              **trial.process) as peer:
            try:
                with connect(binary, config, root, "lead") as lead, ExitStack() as services:
                    if guest:
                        guest.connect(base / "invitation")
                    if options.continuous:
                        services.enter_context(service(binary, config, "relay", root))
                    until = time.monotonic()+30
                    while True:
                        if not options.continuous:
                            run("relay-once")
                        view = lead.call("worker_pool")
                        if len(view["ready"]) == 2:
                            break
                        assert peer.poll() is None and time.monotonic() < until, view
                        time.sleep(.5)
                    epoch = lead.call("status")["epoch"]
                    title = "develop-example" + (" decline-example" if options.scenario == "reject" else "")
                    fields = dict(epoch=epoch, title=title, scope="logic", acceptance="returns 42")
                    lead.call("develop", fail=True, paths=["main.rs"], **fields)
                    lead.call("develop", fail=True, paths=["logic.rs"], command="not allowed", **fields)
                    task = lead.call("develop", paths=["logic.rs"], **fields)
                    assert task["managed"] and task["status"] == "queued"
                    assert not lead.call("worker_distribute", epoch=epoch)["assigned"]
                    if options.continuous:
                        worker = services.enter_context(service(binary, config, "develop", root))
                        deadline = time.monotonic() + 80
                        while True:
                            result = lead.call("task_get", id=task["id"])
                            if result["status"] in ("done", "blocked", "rejected", "expired"):
                                break
                            assert time.monotonic() < deadline and worker.poll() is None, result
                            time.sleep(.4)
                        assert result["status"] == "done", result
                    else:
                        result = run("develop-once")
                    info = lead.call("task_get", id=task["id"])
                    assert options.continuous or result["status"] == "review_ready", (result, info)
                    commit = result["commit"]
                    branch = result["branch"]
                    assert branch.startswith("crew-work/") and git("rev-parse", branch) == commit
                    if not options.continuous:
                        assert git("rev-parse", "crew-integration") == head
                    assert git("diff", "--name-only", head, commit) == "logic.rs"
                    assert "42" in git("show", commit + ":logic.rs")
                    assert info["worker"] == "remote_" + peers[0]
                    if not options.continuous:
                        assert run("relay-once")["states"].get("ready") == 2
                    if options.scenario == "moved":
                        git("commit", "-m", "independent update")
                        git("update-ref", "refs/heads/crew-integration", "HEAD", head)
                        head = git("rev-parse", "HEAD")
                    if not options.continuous:
                        result = run("develop-once")
                    info = lead.call("task_get", id=task["id"])
                    assert info["reviewer"] == "remote_" + peers[1], info
                    assert info["status"] == {"success":"done", "reject":"rejected",
                                               "build-fails":"blocked", "moved":"blocked"}[options.scenario], (result, info)
                    if options.scenario == "success":
                        assert git("rev-parse", "crew-integration") == commit
                        assert commit in result["gate"] and local_os in result["gate"]
                        if options.mac_host:
                            assert "macos" in result["gate"]
                        print("receipt", result["gate"])
                    else:
                        assert git("rev-parse", "crew-integration") == head
                    if options.scenario != "moved":
                        assert git("status", "--porcelain") == original
                        assert git("show", ":logic.rs") == "preserve staged"
                    assert git("rev-parse", "HEAD") == head
                    assert (root / "logic.rs").read_text() == "preserve working copy"
                    assert (root / "untracked.txt").read_text() == "preserve untracked"
                    services.close()
                    assert run("relay-once")["states"].get("ready") == 2
                    assert run("develop-once")["status"] == "idle"
                    turns = list(trial.trace.glob("*.turn"))
                    if guest:
                        assert guest.measure() == 1
                        assert len(turns) == 1 and ".agy." in turns[0].name
                    else:
                        assert len(turns) == (1 if options.scenario == "moved" else 2)
                    assert not any("preserve" in p.read_text() for p in turns)
            finally:
                (base / "stop").touch()
                assert peer.wait(12) == 0
        print("PASS", options.scenario, "isolated branch, scoped changes, independent peers, Git CAS, clean return")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--scenario", choices=["success","reject","build-fails","moved"], default="success")
    parser.add_argument("--mac-host")
    parser.add_argument("--mac-rustc")
    parser.add_argument("--continuous", action="store_true")
    args = parser.parse_args()
    if args.continuous and args.scenario != "success":
        parser.error("continuous mode requires the success scenario")
    exercise(args.bin.resolve(), args)
