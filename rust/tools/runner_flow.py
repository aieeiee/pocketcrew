"""Exercise MCP and runner with offline providers and an optional trusted macOS gate."""
import argparse
from collections import Counter
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
from handoff_flow import Chat, exe


PROVIDERS = {"First": ("codex", "fixture-codex"), "Second": ("agy", "gemini-fixture")}
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def mac_gate(host, env):
    """Only the operator's explicit opt-in extends the isolated fixture environment."""
    remote = os.environ.get("CREW_REMOTE_BIN", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", host):
        raise ValueError("--ssh-check requires a trusted SSH alias")
    if (not re.fullmatch(r"/[A-Za-z0-9_./-]{1,511}", remote)
            or ".." in remote or remote.endswith("/")):
        raise ValueError("Set CREW_REMOTE_BIN to an absolute remote crew-run path")
    ssh = shutil.which("ssh")
    if not ssh or not Path(ssh).is_absolute():
        raise ValueError("OpenSSH is required for --ssh-check")
    # Win32 OpenSSH exits 255 even for a valid host when ProgramData is missing.
    if os.name == "nt":
        env["PROGRAMDATA"] = os.environ["PROGRAMDATA"]
    env["CREW_REMOTE_BIN"] = remote
    env["PATH"] += os.pathsep + str(Path(ssh).parent)
    if Path(shutil.which("ssh", path=env["PATH"])).resolve() != Path(ssh).resolve():
        raise ValueError("Ambiguous ssh executable on fixture PATH")
    script = ("from pathlib import Path; import os; "
              "assert Path('note.txt').read_bytes() == b'updated'; "
              "assert Path('.git/HEAD').read_text().strip() == os.environ['CREW_CANDIDATE']")
    return dict(host=host, os="macos", arch="aarch64", timeout=15,
                command=["/usr/bin/python3", "-I", "-S", "-c", script])


class Trial:
    def __init__(self, root, folder, ssh_check=None):
        self.root = root
        self.folder = folder
        self.db, self.slots = root / "desk.db", root / "fleet.db"
        self.config = root / "policy.json"
        self.repo = root / "repo"
        self.bin, self.trace = root / "bin", root / "trace"
        home, temp = root / "home", root / "temp"
        for directory in [self.bin, self.trace, home, temp, self.repo]:
            directory.mkdir()

        source = Path(__file__).resolve().parent / "fixtures" / "provider_cli.rs"
        binary = exe(self.bin, "codex")
        subprocess.run(["rustc", "--edition", "2024", source, "-o", binary],
                       cwd=root, check=True, timeout=30, creationflags=HIDDEN)
        self.digest = hashlib.sha256(binary.read_bytes()).digest()
        for name in ["agy", "verify"]:
            shutil.copy2(binary, exe(self.bin, name))

        self.git_exe = Path(shutil.which("git")).resolve()
        keep = ["SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PATHEXT", "COMSPEC", "PROGRAMFILES"]
        self.env = {k: os.environ[k] for k in keep if k in os.environ}
        self.env.update(
            HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home), APPDATA=str(home),
            TEMP=str(temp), TMPDIR=str(temp), TMP=str(temp), CODEX_HOME=str(home),
            PATH=os.pathsep.join(map(str, [self.bin, self.git_exe.parent])),
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
            GIT_ALLOW_PROTOCOL="", LC_ALL="C",
        )
        self.options = ["--db", self.db, "--slots", self.slots]
        self.process = dict(env=self.env, cwd=self.root, creationflags=HIDDEN)
        os_name = {"win32": "windows", "linux": "linux", "darwin": "macos"}[sys.platform]
        checks = [dict(os=os_name, command=[str(exe(self.bin, "verify"))], timeout=8)]
        self.ssh_check = ssh_check
        if ssh_check is not None:
            checks.append(mac_gate(ssh_check, self.env))
        self.config.write_text(json.dumps(dict(
            workers=2, reserve_percent=5, timeout=20, refresh_seconds=480,
            repository=str(self.repo), files=["note.txt"], checks=checks,
        )), encoding="utf8")

    def git(self, *args):
        command = [self.git_exe, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                   "-c", "core.autocrlf=false", "-c", "core.hooksPath=/dev/null", *args]
        return subprocess.check_output(command, cwd=self.repo, env=self.env, text=True,
                                       creationflags=HIDDEN, timeout=10).strip()

    def command(self, operation, *args):
        for driver, _ in PROVIDERS.values():
            mock = exe(self.bin, driver)
            assert not mock.is_symlink() and hashlib.sha256(mock.read_bytes()).digest() == self.digest
            assert Path(shutil.which(driver, path=self.env["PATH"])).resolve() == mock
        cmd = [exe(self.folder, "crew-run"), operation, *self.options, *args]
        if operation in ("watch", "once"):
            cmd.extend(["--config", self.config])
        return cmd

    def run(self, operation, *args):
        response = subprocess.run(self.command(operation, *args), **self.process,
                                  capture_output=True, timeout=60 if self.ssh_check else 30,
                                  stdin=subprocess.DEVNULL)
        assert not response.returncode, (operation, response.stderr.decode(errors="replace"))
        assert b"@example.invalid" not in response.stdout and b'"identity"' not in response.stdout
        return json.loads(response.stdout)

    def weekly(self, first, second, probe=True):
        for driver, value in [("codex", first), ("agy", second)]:
            (self.root / (driver + ".weekly")).write_text(str(value), encoding="ascii")
        if probe:
            rows = self.run("probe")["connections"]
            assert len(rows) == 2
            for row, expected in zip(rows, [first, second]):
                obs = row["observation"]
                assert obs["signed_in"] and obs["executable"], row
                assert obs["models"][0]["id"] == PROVIDERS[row["key"]["provider"]][1]
                assert [w["remaining"] for w in obs["windows"] if w["name"] == "weekly"] == [expected/100]

    def turns(self):
        seen = []
        for trace in sorted(self.trace.glob("*.turn")):
            prompt = trace.read_text(encoding="utf8")
            if trace.name.endswith(".agy.turn"):
                prompt = json.loads(prompt)["message"]["content"]
            instruction, data = prompt.split("\n", 1)
            role = "review" if "Independently assess" in instruction else "work"
            seen.append((trace.name.split(".")[-2], role, json.loads(data)))
        return seen

    @contextmanager
    def leader(self):
        args = [exe(self.folder, "crew-mcp"), *self.options, "--actor", "test-lead",
                "--role", "lead", "--auto-lead", "--ttl", "120"]
        with subprocess.Popen(args, **self.process, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as proc:
            try:
                chat = Chat(proc)
                status = chat.call("status")
                assert status["mine"] and status["epoch"] == 1
                yield chat
            finally:
                proc.stdin.close()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise


def dispatch(chat, name, **kwargs):
    task = chat.call("dispatch", epoch=1, scope=name, title=name,
                     acceptance="Confirm the fixture output", **kwargs)
    assert task["managed"] and task["status"] == "queued"
    assert task["order"]["worker"] is None and task["order"]["reviewer"] is None
    return task["id"]


def idle(trial, reason):
    before = trial.turns()
    result = trial.run("once")
    assert result["status"] == "idle" and result["waiting"] == 1, result
    assert result["reasons"][0]["reason"] == reason, result
    assert trial.turns() == before


def quotas(trial, chat):
    for name, (driver, _) in PROVIDERS.items():
        slot = trial.run("register", "--provider", name)
        assert slot == dict(provider=name, number=1, label=None)
        result = trial.run("bind", "--provider", name, "--number", "1", "--driver", driver)
        assert result["ok"]
    assert not list(trial.trace.iterdir()), "registration or binding launched a CLI"
    task = dispatch(chat, "quota-example")
    trial.weekly(0, 0)
    idle(trial, "no_matching_slot")
    trial.weekly(5, 0)
    idle(trial, "no_matching_slot")
    trial.weekly(90, 0)
    with closing(sqlite3.connect(trial.slots)) as db, db:
        assert db.execute("UPDATE fleet SET observed_at=unixepoch()-701 WHERE driver='codex'").rowcount == 1
    assert chat.call("fleet")["connections"][0]["state"] == "stale"
    trial.weekly(0, 0, probe=False)
    idle(trial, "no_matching_slot")
    assert chat.call("fleet")["connections"][0]["state"] == "limited"
    assert not trial.turns()
    print("PASS zero weekly quota, reserve floor and stale balance refresh all prevent inference")

    trial.weekly(90, 0)
    changed = trial.root / "changed-login"
    changed.touch()
    result = trial.run("once")
    assert result["status"] == "blocked", result
    detail = chat.call("task_get", id=task)
    assert "login changed" in detail["evidence"] and not trial.turns(), detail
    changed.unlink()
    trial.weekly(90, 0)
    decision = dict(id=task, epoch=1, reason="Verified synthetic login", decision="retry")
    chat.call("task_decide", fail=True, lease=detail["lease"] - 1, **decision)
    chat.call("task_decide", lease=detail["lease"], **decision)
    author = trial.run("once")
    assert author["status"] == "review_ready" and author["slot"]["provider"] == "First", author
    idle(trial, "independent_reviewer_unavailable")
    trial.weekly(90, 60)
    reviewer = trial.run("once")
    assert reviewer["status"] == "done" and reviewer["slot"]["provider"] == "Second", reviewer
    detail = chat.call("task_get", id=task)
    assert detail["worker"] == "First 1" and detail["reviewer"] == "Second 1"
    assert "assigned_identity" not in detail
    turns = trial.turns()
    assert [(driver, role) for driver, role, _ in turns] == [("codex", "work"), ("agy", "review")]
    assert turns[1][2]["submission"] == detail["evidence"]
    print("PASS preflight login drift, stale decision refusal and independent unpinned review")


def concurrent(trial, chat):
    names = ["parallel-one", "parallel-two"]
    tasks = [dispatch(chat, name) for name in names]
    start = len(trial.turns())
    output, errors = trial.root / "watch.out", trial.root / "watch.err"
    release = trial.root / "continue"

    def wait_until(test):
        stop = time.monotonic() + 12
        while time.monotonic() < stop and watch.poll() is None:
            if test():
                return
            time.sleep(0.05)
        raise AssertionError((output.read_text(), errors.read_text(), chat.call("tasks")))

    def completed():
        records = output.read_bytes().split(b"\n")[:-1]
        return sum(json.loads(line)["status"] == "done" for line in records) == 2

    with output.open("wb") as out, errors.open("wb") as err, subprocess.Popen(
            trial.command("watch"), **trial.process, stdin=subprocess.DEVNULL,
            stdout=out, stderr=err) as watch:
        try:
            wait_until(lambda: all((trial.root / f"{d}.entered").exists() for d in ("codex", "agy")))
            active = [chat.call("task_get", id=task) for task in tasks]
            assert all(t["status"] == "running" for t in active), active
            assert {t["worker"] for t in active} == {"First 1", "Second 1"}
            assert [e["state"] for e in chat.call("fleet")["connections"]] == ["busy", "busy"]
            extra = dispatch(chat, "wait-for-capacity")
            idle(trial, "no_matching_slot")
            cancelled = chat.call("task_decide", id=extra, epoch=1, lease=0, decision="cancel",
                                  reason="Finished the saturation check")
            assert cancelled["status"] == "cancelled"
            release.touch()
            wait_until(completed)
        finally:
            release.touch(exist_ok=True)
            if watch.poll() is None:
                watch.terminate()
                try:
                    watch.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    watch.kill()
                    raise
    messages = errors.read_text(encoding="utf8").splitlines()
    assert messages == ["PocketCrew · ready for approved dispatches · 2 workers · reserve 5% · Ctrl+C to stop"], messages
    turns = trial.turns()[start:]
    assert Counter((data["scope"], role) for _, role, data in turns) == Counter(
        (name, role) for name in names for role in ("work", "review"))
    for task in tasks:
        detail = chat.call("task_get", id=task)
        assert detail["status"] == "done" and detail["lease"] == 2, detail
        assert {detail["worker"], detail["reviewer"]} == {"First 1", "Second 1"}
    assert all(e["state"] == "available" for e in chat.call("fleet")["connections"])
    print("PASS two watch workers overlap, concurrent once cannot double-claim, queued cancellation and exactly one review each")


def reject(trial, chat):
    original = trial.config.read_text(encoding="utf8")
    policy = json.loads(original)
    policy["slots"] = [dict(provider="second", number=1)]
    trial.config.write_text(json.dumps(policy), encoding="utf8")
    task = dispatch(chat, "decline-example")
    author = trial.run("once")
    assert author["status"] == "review_ready" and author["slot"]["provider"] == "Second", author
    idle(trial, "independent_reviewer_unavailable")
    trial.config.write_text(original, encoding="utf8")
    verdict = trial.run("once")
    assert verdict["status"] == "rejected" and verdict["slot"]["provider"] == "First", verdict
    detail = chat.call("task_get", id=task)
    assert "counterexample" in detail["review_evidence"]
    chat.call("task_decide", fail=True, epoch=1, id=task, lease=detail["lease"],
              decision="retry_review", reason="Rejection cannot be overwritten")
    chat.call("task_decide", fail=True, epoch=1, id=task, lease=detail["lease"],
              decision="retry_gate", reason="An ordinary rejection has no approved candidate")
    print("PASS slot allowlist overrides higher headroom and a rejected review cannot use retry_gate")


def integration(trial, chat):
    trial.git("init", "-q", "-b", "main")
    note = trial.repo / "note.txt"
    note.write_bytes(b"initial")
    library = trial.repo / "mathlib.py"
    library.write_text("def scale(n): return twice(n)\ndef twice(n): return n*2\ndef unrelated(): pass", encoding="utf8")
    trial.git("add", "note.txt", "mathlib.py")
    trial.git("commit", "-q", "-m", "Synthetic base")
    trial.git("branch", "crew-integration")
    base = trial.git("rev-parse", "HEAD")
    note.write_bytes(b"untouched working copy")
    prohibited = dispatch(chat, "file-not-allowed", paths=["outside.txt"])
    idle(trial, "repository_or_file_not_permitted")
    chat.call("task_decide", epoch=1, id=prohibited, lease=0,
              decision="cancel", reason="Policy excludes this file")
    wrong = dispatch(chat, "wrong-file", paths=["note.txt"])
    assert trial.run("once")["status"] == "blocked"
    detail = chat.call("task_get", id=wrong)
    assert not detail["commit"] and "outside requested files" in detail["evidence"], detail
    assert trial.git("rev-parse", "crew-integration") == base
    print("PASS unapproved input and output paths leave the integration branch unchanged")

    task = dispatch(chat, "change-example", paths=["note.txt"])
    start = len(trial.turns())
    author = trial.run("once")
    commit = author["commit"]
    assert author["status"] == "review_ready" and commit and commit != base, author
    assert trial.git("rev-parse", "crew-integration") == base
    failed = trial.run("once")
    assert failed["status"] == "blocked" and "Device check failed" in failed["gate"], failed
    assert failed["commit"] == commit and trial.git("rev-parse", "crew-integration") == base
    turns = trial.turns()[start:]
    assert len(turns) == 2 and turns[0][0] != turns[1][0]
    (_, worker, submitted), (_, reviewer, reviewed) = turns
    assert worker == "work" and submitted["files"] == {"note.txt": "initial"}
    assert reviewer == "review" and reviewed["candidate"] == commit
    assert reviewed["before"] == submitted["files"]
    assert reviewed["changed_files"] == {"note.txt": "updated"}
    print("PASS review sees committed input and the exact candidate; a failing local check blocks publication")

    detail = chat.call("task_get", id=task)
    (trial.root / "gate-passes").touch()
    decision = chat.call("task_decide", epoch=1, id=task, lease=detail["lease"],
                        decision="retry_gate", reason="Synthetic device check now passes")
    assert decision["status"] == "gate_ready"
    result = trial.run("once")
    assert result["status"] == "done" and result["commit"] == commit, result
    assert commit in result["gate"] and "local (" in result["gate"]
    assert [p.read_text() for p in trial.trace.glob("*.gate")] == [commit, commit]
    assert trial.turns()[start:] == turns
    assert trial.git("rev-parse", "crew-integration") == commit
    assert trial.git("show", "crew-integration:note.txt") == "updated"
    assert trial.git("rev-parse", "HEAD") == base and note.read_bytes() == b"untouched working copy"
    assert chat.call("task_get", id=task)["status"] == "done"
    print("PASS retry_gate checks the same commit without more model calls and preserves the dirty checkout")
    if trial.ssh_check:
        assert f"{trial.ssh_check} (macos aarch64)" in result["gate"], result
        print("PASS macOS aarch64 verified the detached candidate and generated file over SSH")
    interrupted(trial, chat, task, base, commit, result["gate"])
    if not trial.ssh_check:
        library.write_text("def scale(n): return 'uncommitted'", encoding="utf8")
        mapped_review(trial, chat)


def mapped_review(trial, chat):
    policy = json.loads(trial.config.read_text(encoding="utf8"))
    policy.update(files=["consumer.py"], review_sources=["mathlib.py"])
    trial.config.write_text(json.dumps(policy), encoding="utf8")
    task = dispatch(chat, "mapping-example", paths=["consumer.py"])
    start = len(trial.turns())
    commit = trial.run("once")["commit"]
    assert trial.run("once")["status"] == "blocked"
    detail = chat.call("task_get", id=task)
    assert "structured answer" in detail["review_evidence"]
    assert trial.git("rev-parse", "crew-integration") != commit
    (trial.root / "review-valid").touch()
    chat.call("task_decide", epoch=1, id=task, lease=detail["lease"],
              decision="retry_review", reason="Repeat independent review of the same revision")
    result = trial.run("once")
    assert result["status"] == "done" and result["commit"] == commit
    work, initial, retry = trial.turns()[start:]
    assert "code_map" not in work[2] and initial[2] == retry[2]
    assert initial[2]["candidate"] == commit
    assert [item["source"] for item in initial[2]["code_map"]] == [
        "def scale(n): return twice(n)", "def twice(n): return n*2"]
    print("PASS candidate-only context and same-commit review retry after malformed verdict")


def interrupted(trial, chat, task, base, commit, receipt):
    """Rewind only the disposable desk to Landing after the Git CAS succeeded."""
    turns = trial.turns()
    checks = sorted(trial.trace.glob("*.gate"))
    with closing(sqlite3.connect(trial.db)) as db:
        desk = json.loads(db.execute("SELECT body FROM desk WHERE id=1").fetchone()[0])
        item = next(t for t in desk["tasks"] if t["id"] == task)
        proof = item["prepared"]
        assert item["phase"] == "Done" and proof["evidence"] == receipt
        assert item["revision"]["commit"] == proof["commit"] == commit
        session, actor, args = db.execute(
            "SELECT session, actor, args FROM audit WHERE tool='run_prepare' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prepared = json.loads(args)
        assert prepared["id"] == task and prepared["lease"] == item["lease"]
        assert all(prepared[k] == v for k, v in proof.items())
        item.update(phase="Landing", holder=dict(session=session, actor=actor, expires=0), gate=None)

        def restore():
            with db:
                assert db.execute("UPDATE desk SET body=? WHERE id=1", (json.dumps(desk),)).rowcount == 1
            interrupted = chat.call("task_get", id=task)
            assert interrupted["status"] == "expired" and interrupted["recoverable"]

        for field, key, mismatch in [(proof, "policy", "0" * 64), (item["revision"], "commit", base)]:
            original = field[key]
            assert original != mismatch
            field[key] = mismatch
            restore()
            idle(trial, "inspect_interrupted_publication")
            assert chat.call("task_get", id=task)["status"] == "expired"
            field[key] = original
        restore()
        recovered = trial.run("once")
        assert recovered == dict(id=task, status="done", recovered=True, commit=commit, gate=receipt), recovered
        assert chat.call("task_get", id=task)["status"] == "done"
        assert db.execute("SELECT count(*) FROM audit WHERE tool='run_reconcile'").fetchone()[0] == 1
        assert trial.run("once")["waiting"] == 0
    assert trial.git("rev-parse", "crew-integration") == commit
    assert trial.git("rev-parse", "HEAD") == base
    assert (trial.repo / "note.txt").read_bytes() == b"untouched working copy"
    assert trial.turns() == turns and sorted(trial.trace.glob("*.gate")) == checks
    print("PASS interrupted publication rejects mismatched policy and commit, then recovers once without inference or checks")


def check(folder, ssh_check=None):
    if not __debug__:
        raise RuntimeError("Run without -O")
    if not all(exe(folder, name).is_file() for name in ("crew-run", "crew-mcp")):
        raise FileNotFoundError("Build crew-run and crew-mcp first")
    with tempfile.TemporaryDirectory(prefix="crew-runner-") as directory:
        trial = Trial(Path(directory).resolve(), folder, ssh_check)
        with trial.leader() as chat:
            quotas(trial, chat)
            concurrent(trial, chat)
            reject(trial, chat)
            integration(trial, chat)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--ssh-check", metavar="HOST",
                        help="also check the synthetic commit on a trusted Mac alias using absolute CREW_REMOTE_BIN")
    args = parser.parse_args()
    check(args.bin.resolve(), args.ssh_check)
