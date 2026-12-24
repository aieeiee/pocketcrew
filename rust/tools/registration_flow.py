"""Test registration and recovery with a private fake transport. No real SSH or CLI."""
import argparse
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from dashboard_flow import browser_api, executable


@contextmanager
def fixture(folder):
    with tempfile.TemporaryDirectory(prefix="crew-registration-") as tmp:
        root = Path(tmp).resolve()
        home = root / "home"
        (home/".ssh").mkdir(parents=True)
        names = ("setup", "offline", "old", "python", "arch", "broken", "lost")
        hosts = [name + ".invalid" for name in names]
        (home/".ssh/config").write_text("Host " + " ".join(hosts) + "\n", encoding="ascii")
        env = {k: os.environ[k] for k in ("SYSTEMROOT","SYSTEMDRIVE","WINDIR","COMSPEC","PATHEXT")
               if k in os.environ}
        env.update(PATH=str(root), HOME=str(home), USERPROFILE=str(home),
                   CREW_ENROLLMENT_TEST=str(root), TEMP=str(root), TMPDIR=str(root))
        source = Path(__file__).resolve().parent/"fixtures"/"registration_transport.rs"
        subprocess.run(["rustc", "--edition", "2024", source, "-o", executable(root,"ssh")],
                       cwd=root, check=True, timeout=60, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        shutil.copy2(executable(folder,"crew-dashboard"),executable(root,"crew-dashboard"))
        node = root/"nodes"/"macos-arm64"/"crew-run"
        node.parent.mkdir(parents=True)
        node.write_bytes(b"fixture")
        node.with_suffix(".sha256").write_text(hashlib.sha256(b"fixture").hexdigest(), encoding="ascii")
        with browser_api(root,root/"desk.db",root/"slots.db",env=env) as api:
            assert api(path="/api/devices") == {"hosts":hosts,"devices":[]}
            yield api, root, node


def check(folder):
    with fixture(folder) as (api, root, node):
        def discover(name, status=409):
            return api({"host":name+".invalid"},status,path="/api/discover")
        uploads = root/"uploads"
        for name, code in (("offline","ssh_unavailable"), ("old","node_present"),
                           ("python","python_missing"), ("arch","platform_unsupported"),
                           ("setup","node_missing")):
            result = discover(name)
            assert result == {"error":code}, (name,result)
        assert discover("broken")["error"] != "node_missing"
        assert discover("not-configured",400)=={"error":"invalid_route"}
        assert not api(path="/api/devices")["devices"]
        assert not uploads.exists()
        print("PASS offline, existing, missing Python, unsupported platform, missing node and malformed response")
        node.write_bytes(b"corrupted")
        assert discover("setup")=={"error":"bundle_invalid"}
        api({"host":"setup.invalid"},403,"null","/api/install")
        assert api({"host":"setup.invalid"},409,path="/api/install")=={"error":"bundle_invalid"}
        assert not uploads.exists()
        node.write_bytes(b"fixture")
        assert api({"host":"lost.invalid"},409,path="/api/install")=={"error":"install_unconfirmed"}
        assert uploads.read_bytes()==b"1"
        assert api({"host":"setup.invalid"},path="/api/install")=={"ok":True}
        assert api({"host":"setup.invalid"},409,path="/api/install")=={"error":"node_present"}
        assert uploads.read_bytes()==b"11"
        assert not api(path="/api/devices")["devices"]
        device=discover("setup",200)["device"]
        assert device["name"]=="Fixture Mac" and device["host"]=="setup.invalid"
        (root/"replaced").touch()
        assert discover("setup")=={"error":"device_changed"}
        assert api(path="/api/devices")["devices"]==[device]
        assert not api()["slots"]
        print("PASS verified bundle, uncertain receipt, explicit install, duplicate prevention, readback and identity drift")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--bin",type=Path,default=Path("target/release"))
    check(parser.parse_args().bin.resolve())
