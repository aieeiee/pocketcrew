import hashlib
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def require(ok):
    if not ok:
        raise ValueError()


def client(profile):
    require(re.fullmatch(r"\.claude(?:-[A-Za-z0-9_-]+)?", profile))
    home = Path.home()
    folder = home / profile
    require(folder.is_dir() and folder.resolve().parent == home.resolve() and not folder.is_symlink())
    paths = [home / ".local/bin", home / "node/bin"]
    if os.name != "nt":
        paths.extend([Path("/opt/homebrew/bin"), Path("/usr/local/bin")])
    paths.extend(Path(p) for p in os.get_exec_path() if p and Path(p).is_absolute())
    name = "claude.exe" if os.name == "nt" else "claude"
    forbidden = {home.resolve(), Path.cwd().resolve()}
    paths = [p for p in paths if p.is_absolute() and os.path.isdir(p) and p.resolve() not in forbidden]
    cli = next(p / name for p in paths if (p / name).is_file() and os.access(p / name, os.X_OK))
    keys = ("HOME USERPROFILE SYSTEMROOT SYSTEMDRIVE TEMP TMP TMPDIR WINDIR LOCALAPPDATA APPDATA "
            "PROGRAMDATA PROGRAMFILES PATHEXT COMSPEC HOMEDRIVE HOMEPATH USER LOGNAME SHELL USERNAME "
            "COMPUTERNAME PROCESSOR_ARCHITECTURE").split()
    env = {k: v for k, v in os.environ.items() if k.upper() in keys}
    env.update(PATH=os.pathsep.join(map(str, paths)), CLAUDE_CONFIG_DIR=str(folder),
               TERM="xterm-256color", CLAUDE_CODE_DISABLE_TERMINAL_TITLE="1",
               DISABLE_AUTOUPDATER="1", LANG="en_US.UTF-8")
    return str(cli), env


def account(cli, env):
    out = subprocess.run([cli, "auth", "status", "--json"], stdin=subprocess.DEVNULL,
                         capture_output=True, env=env, timeout=7, check=True)
    data = json.loads(out.stdout)
    require(data["loggedIn"] is True and data["authMethod"] == "claude.ai")
    email = data["email"].strip().lower()
    require(re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", email) and email.isascii())
    identity = hashlib.sha256(b"pocketcrew-identity-v1\0claude\0" + email.encode()).hexdigest()
    return identity, data.get("orgId"), data.get("subscriptionType")


def reset_time(match, now):
    month = "jan feb mar apr may jun jul aug sep oct nov dec".split().index(match["month"].lower()) + 1
    hour = int(match["hour"])
    require(1 <= hour <= 12)
    hour = hour % 12 + (12 if match["half"].lower() == "pm" else 0)
    zone = ZoneInfo(match["zone"])
    year = datetime.fromtimestamp(now, zone).year
    found = set()
    for y in (year, year + 1):
        for fold in (0, 1):
            try:
                value = datetime(y, month, int(match["day"]), hour, int(match["minute"] or 0),
                                 tzinfo=zone, fold=fold)
            except ValueError:
                continue
            stamp = int(value.timestamp())
            if now < stamp <= now + 8 * 86400 and datetime.fromtimestamp(stamp, zone) == value:
                found.add(stamp)
    require(len(found) == 1)
    return found.pop()


def parse(text, now):
    body = re.sub(r"[\s\u2500-\u259f]+", "", text)
    require(not re.search(r"ratelimited|couldn.tloadusage|failedtoloadusage", body, re.I))
    groups = {}
    for section in re.split(r"Currentweek\(", body, flags=re.I)[1:]:
        label = re.match(r"(allmodels|fable)\)", section, re.I)
        if not label:
            continue
        match = re.match(r"(?P<used>\d{1,3})%usedresets(?P<month>[a-z]{3})(?P<day>\d{1,2})"
                         r"(?:,|at)(?P<hour>\d{1,2})(?::(?P<minute>\d\d))?(?P<half>am|pm)"
                         r"\((?P<zone>[A-Za-z0-9/_.+-]+)\)", section[label.end():], re.I)
        require(match and int(match["used"]) <= 100)
        pool = "all" if label[1].lower() == "allmodels" else "Fable"
        row = dict(pool=pool, name="weekly", remaining=(100-int(match["used"]))/100,
                   reset=reset_time(match, now))
        require(groups.setdefault(pool, row) == row)
    require("all" in groups)
    return list(groups.values())


@contextmanager
def terminal(command, env):
    if os.name == "nt":
        from winpty import PtyProcess
        proc = PtyProcess.spawn(command, env=env, cwd=os.getcwd(), dimensions=(55, 130))
        try:
            yield lambda: proc.read(16384), proc.write
        finally:
            if proc.isalive():
                proc.terminate(force=True)
    else:
        import fcntl
        import pty
        import struct
        import termios
        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 55, 130, 0, 0))
            proc = subprocess.Popen(command, env=env, stdin=slave, stdout=slave, stderr=slave,
                                    start_new_session=True)
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        try:
            yield lambda: os.read(master, 16384).decode("utf8", "replace"), lambda s: os.write(master, s.encode())
        finally:
            os.close(master)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(2)


def compact(raw):
    plain = re.sub(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~])", "", raw)
    return re.sub(r"[\x00-\x20\s]+", "", plain)


def ready(body):
    return ("\u276f" in body and "ClaudeCode" in body and
            any(word in body for word in ("shortcuts", "shift+tab", "automodeon", "foragents")) and
            not re.search(r"trust|sign[ -]?in|onboard|entertoconfirm|loginrequired|approve", body, re.I))


def screen(read, send):
    chunks = queue.Queue(128)

    def pump():
        try:
            while True:
                block = read()
                if not block:
                    break
                chunks.put_nowait(block)
        except (OSError, EOFError, queue.Full):
            pass

    threading.Thread(target=pump, daemon=True).start()

    def receive(seconds):
        end = time.monotonic() + seconds
        raw = ""
        while time.monotonic() < end:
            try:
                chunk = chunks.get(timeout=max(0, end-time.monotonic()))
            except queue.Empty:
                break
            if "\x1b[6n" in chunk and os.name != "nt":
                send("\x1b[1;1R")
            raw += chunk
            require(len(raw) < 1024*1024)
        return compact(raw)

    try:
        initial = receive(5)
        require(ready(initial))
        send("/usage")
        menu = receive(0.8)
        require(ready(initial + menu.replace("/team-onboarding", "")) and "/usage" in menu and
                re.search(r"show(?:sessioncost|planusage)", menu, re.I))
        send("\r")
        return parse(receive(8), time.time())
    finally:
        for key, delay in [("\x1b", .3), ("\x03", .35), ("\x03", 1)]:
            try:
                send(key)
                time.sleep(delay)
            except (EOFError, OSError):
                break


def measure(profile):
    cli, env = client(profile)
    before = account(cli, env)
    command = [cli, "--setting-sources", "user", "--strict-mcp-config", "--settings",
               '{"disableAllHooks":true,"enabledPlugins":{}}']
    with terminal(command, env) as (read, send):
        windows = screen(read, send)
    require(account(cli, env) == before)
    return dict(identity=before[0], windows=windows)


if __name__ == "__main__":
    try:
        require(len(sys.argv) in (2, 4))
        if len(sys.argv) == 4:
            require(socket.gethostname().casefold() == sys.argv[2].casefold())
            require(Path(sys.argv[3]).is_absolute())
            os.chdir(sys.argv[3])
        print(json.dumps(measure(sys.argv[1])))
    except Exception:
        sys.exit(1)
