import argparse
import os
from pathlib import Path
import subprocess
import tempfile
import time

from bootstrap_flow import pc
from dashboard_flow import executable
from mesh_flow import enroll, view
from handoff_flow import chat


def check(folder):
    with tempfile.TemporaryDirectory(prefix="crew-headless-") as td:
        root = Path(td)
        home = root / "Desk"
        with pc(root, folder, "Worker") as worker:
            with pc(root, folder, "Desk") as desk:
                peer = enroll(desk, worker)
            env = {key: os.environ[key] for key in
                   ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT")
                   if key in os.environ}
            env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home),
                       APPDATA=str(home), PATH=str(home / "empty"), COMPUTERNAME=home.name,
                       TMP=str(home), TEMP=str(home), TMPDIR=str(home))
            cmd = [executable(home / "app", "crew-dashboard"), "--headless",
                   "--db", home / "desk.db", "--slots", home / "slots.db"]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            for conflict in (["--port", "0"], ["--open"]):
                rejected = subprocess.run(cmd + conflict, env=env, capture_output=True,
                                          creationflags=flags, timeout=8)
                assert rejected.returncode and b"--headless" in rejected.stderr
            with subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, creationflags=flags) as service:
                try:
                    assert b"headless monitor active" in service.stdout.readline()
                    second = subprocess.run(cmd, env=env, capture_output=True, creationflags=flags,
                                            timeout=10)
                    assert second.returncode and b"peer_registry_busy" in second.stderr
                    for _ in range(2):
                        with pc(root, folder, "Desk") as secondary:
                            deadline = time.monotonic() + 45
                            while True:
                                state = view(secondary)
                                assert state["secondary"] and service.poll() is None
                                if any(row["id"] == peer and row["online"] and row.get("observation") for row in state["peers"]):
                                    break
                                assert time.monotonic() < deadline
                                time.sleep(.25)
                        assert service.poll() is None
                        with chat(folder, home, "reader") as reader:
                            latest = reader.call("observe")
                            assert not latest["stale"]
                            assert latest["peers"][0]["observation"]["seq"] > 0
                        with chat(folder, home, "worker", role="worker") as worker_chat:
                            worker_chat.call("observe", fail=True)
                finally:
                    service.terminate()
                    service.wait(timeout=10)
            with pc(root, folder, "Desk") as desk:
                assert not view(desk)["secondary"]
            print("PASS headless conflicts, single owner, peer reconnect, two UI lifetimes, lock release")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin-dir", type=Path, required=True)
    check(parser.parse_args().bin_dir.resolve())
