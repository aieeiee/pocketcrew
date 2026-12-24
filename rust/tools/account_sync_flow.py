from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import account_sync as controller


def rejected(call):
    try:
        call()
    except (ValueError, TypeError):
        return
    raise AssertionError("accepted invalid config")


def exercise():
    with tempfile.TemporaryDirectory(prefix="account-sync-") as tmp:
        base = Path(tmp).resolve()
        registry, probe, config, receipt = [base / n for n in ("db", "probe.py", "config.json", "receipt")]
        registry.touch()
        row = dict(driver="codex", profile="default", state="in", identity="a"*64, windows=[])
        payload = dict(name="workstation", os="windows", rows=[row])
        probe.write_text("import sys\nprint(" + repr(json.dumps(payload)) + " if not sys.argv[1:] else sys.argv[1])")
        (base/"ingest").write_text(
            "import sys,pathlib\nassert sys.argv[1] == str(pathlib.Path('db').absolute())\n"
            "pathlib.Path('receipt').write_bytes(sys.stdin.buffer.read())\n")
        local = dict(id="node", name="Workstation", python=sys.executable, peer="f"*32)
        remote = dict(id="remote", name="other", python="python3", ssh="server")
        settings = dict(registry=str(registry), probe=str(probe), binary=sys.executable, devices=[local])

        def write(devices):
            config.write_text(json.dumps(dict(settings, devices=devices)))

        write([local])
        out = StringIO()
        with redirect_stdout(out):
            assert controller.sync(config, True) == 0
            assert not receipt.exists()
            assert controller.sync(config, False) == 0
        assert "a"*64 not in out.getvalue() and "default" not in out.getvalue()
        value = json.loads(receipt.read_bytes())
        assert value["peer"] == local["peer"] and value["rows"] == [row] and not value["offline"]
        assert value["device"] == local["id"] and value["name"] == local["name"]
        job = controller.prepare(config)[3][0]
        assert controller.invoke_script(job, probe.read_bytes(), base, ["ok"]).strip() == b"ok"
        rejected(lambda: controller.invoke_script(job, b"", base, ["x;bad"]))
        with controller.exclusive(registry):
            try:
                controller.sync(config, True)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("overlap")
        subject = "a"*64
        auth = dict(rows=[dict(driver="claude", state="in", identity=subject, profile="default")])
        routes = {job[0]:{".claude":str(base)}}
        with patch.object(controller, "invoke", return_value=json.dumps(dict(identity="b"*64, windows=[])).encode()) as call:
            assert controller.measure(job, auth, routes, b"", registry, "ignored")["received"] == 0
            assert controller.measure(job, auth, routes, b"", registry, "ignored")["deferred"] == 1
            assert call.call_count == 1
        with patch.object(controller, "invoke") as run:
            for changed in (dict(ssh="-F"), dict(ssh="host;arg"), dict(python="python -c"),
                            dict(id="NODE"), dict(peer=local["peer"]), dict(peer="0"*40)):
                write([local, dict(remote, **changed)])
                rejected(lambda: controller.sync(config, False))
            assert not run.called
        write([remote])
        with patch.object(controller, "executable", side_effect=str):
            job = controller.prepare(config)[3][0]
        cmd = job[2]
        assert "-oStrictHostKeyChecking=yes" in cmd and "-oBatchMode=yes" in cmd
        assert "-oClearAllForwardings=yes" in cmd and cmd[-5:] == ["server", "python3", "-I", "-B", "-"]
        with patch.object(controller, "invoke") as run:
            run.return_value = json.dumps(payload).encode()
            batch, state = controller.observe(job, b"", base)
            assert state == "host_changed" and batch["offline"] and not batch["rows"]
            run.return_value = b"invalid"
            assert controller.observe(job, b"", base)[1] == "invalid"
            run.return_value = json.dumps(dict(payload, name="other", rows=[dict(row, state="unknown")])).encode()
            batch, state = controller.observe(job, b"", base)
            assert state == "partial" and not batch["offline"]
            run.side_effect = subprocess.TimeoutExpired("probe", 1)
            assert controller.observe(job, b"", base)[1] == "timeout"
            run.side_effect = subprocess.CalledProcessError(255, cmd)
            assert controller.observe(job, b"", base)[1] == "offline"
        write([local])
        (base/"ingest").write_text("raise SystemExit(1)\n")
        with redirect_stdout(StringIO()):
            assert controller.sync(config, False) == 1
        print("PASS preflight, lock, dry run, private output, ingest, peer, SSH scope, mismatch, partial and failures")


if __name__ == "__main__":
    exercise()
