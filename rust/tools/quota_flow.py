import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from dashboard_flow import browser_api, executable, rpc


def check(folder):
    with tempfile.TemporaryDirectory(prefix="crew-quota-") as temp:
        root = Path(temp)
        home = root / "home"
        binaries = root / "bin"
        for item in (home, binaries, root / "trace"):
            item.mkdir()
        subprocess.run(["rustc", "--edition=2024", Path(__file__).parent / "fixtures/provider_cli.rs",
                        "-o", executable(binaries, "agy")], check=True, cwd=root)
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT") if k in os.environ}
        env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home), APPDATA=str(home),
                   PATH=str(binaries), COMPUTERNAME="fixture", TMP=str(home), TEMP=str(home), TMPDIR=str(home))
        registry = root / "slots.db"
        desk = root / "desk.db"
        rpc(folder, desk, registry, [("slots", {})])
        registry.touch(exist_ok=True)

        def run(action):
            raw = subprocess.check_output([executable(folder, "crew-monitor"), action, "--slots", registry],
                                          cwd=root, env=env, timeout=60)
            assert b"@example.invalid" not in raw and b"local_identity" not in raw
            return json.loads(raw)

        for label, amount, slot in [("alpha", 0, 1), ("beta", 84, 2), ("alpha", 55, 1), ("alpha", 55, 1)]:
            (root / "agy.user").write_text(label)
            (root / "agy.weekly").write_text(str(amount))
            result = run("collect")
            row = next(item for item in result["accounts"] if item["driver"] == "agy")
            assert row["slot"]["number"] == slot and row["observe_only"]
            time.sleep(1)
        archive = run("history")
        assert len(archive) == 3, archive
        assert [s["windows"][1]["remaining"] for s in archive] == [0.55, 0, 0.84]
        assert all(s["windows"][1]["reset"] for s in archive)
        slots, summary = rpc(folder, desk, registry, [("slots", {}), ("quota_history", {})])
        assert summary == archive and len(slots["slots"]) == 2
        with browser_api(folder, desk, registry, env=env) as api:
            assert api()["quota_history"] == archive
        print("PASS A-B-A, reused numbers, reset timestamps, CLI archive, MCP, dashboard, no login data")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path, required=True)
    check(parser.parse_args().bin.resolve())
