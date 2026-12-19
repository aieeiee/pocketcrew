import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from handoff_flow import chat, exe
import runner_flow


def exercise_handoff(folder, root):
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE") if key in os.environ}
    env.update({key: str(root) for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
                                          "TMP", "TEMP", "TMPDIR", "CODEX_HOME")})
    with patch.dict(os.environ, env, clear=True), ExitStack() as stack:
        old = stack.enter_context(chat(folder, root, "first", ttl=5))
        new = stack.enter_context(chat(folder, root, "second", ttl=120))
        worker = stack.enter_context(chat(folder, root, "author", "worker", ttl=120))
        reviewer = stack.enter_context(chat(folder, root, "reviewer", "worker", ttl=120))
        assert old.call("status")["mine"]
        assert not new.call("status")["mine"]
        old.call("checkpoint", epoch=1, summary="scope approved", next="verify fixture")
        request = dict(title="synthetic work", scope="fixture", acceptance="distinct reviewer")
        task = old.call("task_add", epoch=1, **request)
        active = worker.call("task_claim")
        assert active["id"] == task["id"]
        assert reviewer.call("task_claim") is None
        time.sleep(6)
        assert old.proc.poll() is None
        assumed = new.call("status")
        assert assumed["mine"] and assumed["epoch"] == 2
        assert assumed["checkpoint"]["next"] == "verify fixture"
        old.call("task_add", fail=True, epoch=2, **dict(request, scope="stale"))
        old.call("checkpoint", fail=True, epoch=2, summary="late", next="overwrite")
        assert old.proc.poll() is None
        assert new.call("status")["checkpoint"]["next"] == "verify fixture"
        print("PASS live idle lead fenced; checkpoint and worker lease survive automatic succession")

        worker.call("task_report", id=task["id"], lease=active["lease"],
                    outcome="ready", evidence="fixture generated")
        assert worker.call("task_claim") is None
        review = reviewer.call("task_claim")
        assert review["id"] == task["id"] and review["status"] == "reviewing"
        assert review["evidence"] == "fixture generated"
        reviewer.call("task_review", id=task["id"], lease=review["lease"],
                      accept=True, evidence="independent fixture check")
        done = new.call("task_get", id=task["id"])
        assert (done["status"], done["worker"], done["reviewer"]) == ("done", "author", "reviewer")
        print("PASS work completes after handoff; self-review denied and independent review recorded")

        blocked = new.call("task_add", epoch=2, **dict(request, scope="missing-input"))
        claim = worker.call("task_claim")
        worker.call("task_report", id=blocked["id"], lease=claim["lease"],
                    outcome="blocked", evidence="missing fixture")
        state = new.call("status")
        assert state["counts"] == {"done": 1, "blocked": 1}
        assert [row["id"] for row in state["exceptions"]] == [blocked["id"]]
        assert not (root / "slots.db").exists()
        print("PASS only blocked work reaches the lead exception list")


def main():
    if not __debug__:
        raise SystemExit("Run without Python optimization")
    parser = argparse.ArgumentParser(description="Offline rehearsal with temporary SQLite and Git data")
    parser.add_argument("--bin", type=Path, required=True)
    args = parser.parse_args()
    folder = args.bin.resolve(strict=True)
    binaries = {name: hashlib.sha256(exe(folder, name).read_bytes()).hexdigest()
                for name in ("crew-mcp", "crew-run")}
    with tempfile.TemporaryDirectory(prefix="crew-rehearsal-") as root:
        exercise_handoff(folder, Path(root).resolve())
    runner_flow.check(folder)
    print(json.dumps({"result": "passed", "providers": "synthetic", "gate": "local",
                      "binary_sha256": binaries}, sort_keys=True))


if __name__ == "__main__":
    main()
