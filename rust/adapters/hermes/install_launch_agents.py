import argparse
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile

NODE = "org.pocketcrew.node"
USAGE = "org.pocketcrew.hermes-usage"
LABELS = (NODE, USAGE)
MARK = "POCKETCREW_MANAGED_AGENT"
VERSION = "org.pocketcrew.v1"


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def check_file(path):
    require(path and path.is_absolute() and path.is_file() and os.access(path, os.X_OK), "missing executable")
    return str(path)


def definitions(home, args):
    require(re.fullmatch("[0-9a-f]{32}", args.lead or ""), "invalid lead")
    base = home / ".pocketcrew"
    src = args.hermes_src
    hermes = args.hermes_home
    for path in (src, hermes):
        require(path and path.is_absolute() and path.is_dir(), "missing Hermes directory")
    python = check_file(args.python)
    node = check_file(base / "bin/crew-dashboard")
    monitor = check_file(base / "bin/crew-monitor")
    adapter = base / "adapters/crew_hermes_google.py"
    require(adapter.is_file() and not adapter.is_symlink(), "missing usage adapter")
    slots = str(base / "data/slots.db")
    desk = str(base / "data/desk.db")
    paths = [str(base / "bin"), str(home / ".local/bin"), "/opt/homebrew/bin",
             "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    require(all(os.pathsep not in p for p in paths), "unsafe search path")
    env = {MARK: VERSION, "HOME": str(home), "PATH": os.pathsep.join(paths)}
    common = dict(RunAtLoad=True, WorkingDirectory=str(base), ProcessType="Background",
                  StandardOutPath="/dev/null", StandardErrorPath="/dev/null", Umask=0o077)
    return {
        NODE: dict(common, Label=NODE, KeepAlive=True, ThrottleInterval=30,
                   EnvironmentVariables=dict(env, CREW_ALLOW_OVERLAY="1", CREW_CAPACITY_ENFORCE="1"),
                   ProgramArguments=[node, "--headless", "--slots", slots, "--db", desk]),
        USAGE: dict(common, Label=USAGE, StartInterval=900,
                    EnvironmentVariables=dict(env, HERMES_HOME=str(hermes)),
                    ProgramArguments=[python, "-I", "-B", str(adapter), "--hermes-src", str(src),
                                      "--lead", args.lead, "--slots", slots, "--monitor", monitor]),
    }


def control(*args):
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, timeout=35)


def loaded(domain, label, path):
    answer = control("print", domain + "/" + label)
    if answer.returncode:
        require(answer.returncode in (3, 113) or "could not find service" in answer.stderr.lower(),
                "cannot inspect service")
        return False
    require(path.exists() and "path = " + str(path) in {line.strip() for line in answer.stdout.splitlines()},
            "foreign service label")
    return True


def existing(path, label, uid, home):
    require(not path.is_symlink(), "symlink refused")
    if not path.exists():
        return None
    require(path.is_file() and path.stat().st_uid == uid, "foreign file")
    with path.open("rb") as f:
        body = plistlib.load(f)
    require(body.get("Label") == label and body.get("EnvironmentVariables", {}).get(MARK) == VERSION,
            "unmanaged plist")
    args = body.get("ProgramArguments", [])
    base = home / ".pocketcrew"
    expected = base / ("bin/crew-dashboard" if label == NODE else "adapters/crew_hermes_google.py")
    require(str(expected) in args, "foreign command")
    return body


def create(path, data):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as temp:
            plistlib.dump(data, temp)
            temp.flush()
            os.fsync(temp.fileno())
        os.link(temporary, path)
    finally:
        os.unlink(temporary)


def install(home, uid, args):
    domain = "gui/" + str(uid)
    require(control("print", domain).returncode == 0, "macOS GUI login required")
    folder = home / "Library/LaunchAgents"
    require(not folder.is_symlink() and not folder.parent.is_symlink(), "unsafe LaunchAgents directory")
    desired = {} if args.uninstall else definitions(home, args)
    if not args.uninstall:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.exists():
        require(folder.stat().st_uid == uid, "foreign LaunchAgents directory")
    paths = {name: folder / (name + ".plist") for name in LABELS}
    state = {}
    for label, path in paths.items():
        old = existing(path, label, uid, home)
        active = loaded(domain, label, path)
        require(args.uninstall or old is None or old == desired[label],
                "configuration changed, uninstall managed agents first")
        state[label] = (old, active)
    if args.uninstall:
        for label in reversed(LABELS):
            old, active = state[label]
            if active:
                require(control("bootout", domain + "/" + label).returncode == 0, "bootout failed")
            if old:
                require(existing(paths[label], label, uid, home) == old, "plist changed")
                paths[label].unlink()
        print("Managed agents removed")
        return
    created = []
    started = []
    try:
        for label in LABELS:
            old, active = state[label]
            if old is None:
                create(paths[label], desired[label])
                created.append(label)
            if not active:
                require(control("bootstrap", domain, str(paths[label])).returncode == 0, "bootstrap failed")
                started.append(label)
            require(loaded(domain, label, paths[label]), "launchd registration not confirmed")
    except Exception:
        for label in reversed(started):
            control("bootout", domain + "/" + label)
        for label in reversed(created):
            if existing(paths[label], label, uid, home) == desired[label]:
                paths[label].unlink()
        raise
    print("Both agents registered, usage interval 900 seconds")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lead")
    parser.add_argument("--hermes-home", type=Path)
    parser.add_argument("--hermes-src", type=Path)
    parser.add_argument("--python", type=Path)
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()
    try:
        require(sys.platform == "darwin" and os.getuid() != 0, "run as the logged-in macOS user")
        install(Path.home(), os.getuid(), args)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        print("LaunchAgent operation failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
