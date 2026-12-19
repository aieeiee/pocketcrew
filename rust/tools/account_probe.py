import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
WINDOWS = os.name == "nt"
OS = "windows" if WINDOWS else "macos" if sys.platform == "darwin" else "linux"
FIELDS = ("PATH HOME USERPROFILE SYSTEMROOT SYSTEMDRIVE TEMP TMP TMPDIR WINDIR LOCALAPPDATA "
          "APPDATA PROGRAMDATA PROGRAMFILES PATHEXT COMSPEC HOMEDRIVE HOMEPATH LANG USER LOGNAME SHELL").split()


def search_path():
    paths = [HOME / ".local/bin", HOME / "node/bin"]
    if WINDOWS:
        paths.extend([HOME / "AppData/Local/agy/bin", HOME / "AppData/Roaming/npm"])
    else:
        paths.extend(map(Path, ["/opt/homebrew/bin", "/usr/local/bin"]))
    paths.extend(map(Path, os.get_exec_path()))
    return list(dict.fromkeys(p for p in paths if p.is_absolute() and p not in (HOME, Path.cwd()) and os.path.isdir(p)))


def command(driver, paths):
    for base in paths:
        binary = base / (driver + ".exe" if WINDOWS else driver)
        if binary.is_file() and os.access(binary, os.X_OK):
            return [str(binary)]
        if not WINDOWS or not (base / (driver + ".cmd")).is_file():
            continue
        if driver == "codex":
            for arch, target in (("x64", "x86_64"), ("arm64", "aarch64")):
                package = base / "node_modules/@openai/codex"
                vendor = package / ("node_modules/@openai/codex-win32-" + arch) / "vendor"
                for parent in (vendor, package / "vendor"):
                    for sub in ("bin", "codex"):
                        binary = parent / (target + "-pc-windows-msvc") / sub / "codex.exe"
                        if binary.is_file():
                            return [str(binary)]
        if driver == "claude":
            script = base / "node_modules/@anthropic-ai/claude-code/cli.js"
            node = next((p / "node.exe" for p in paths if (p / "node.exe").is_file()), None)
            if node and script.is_file():
                return [str(node), str(script)]
        if driver == "grok":
            return [str(base / "grok.cmd")]


def fingerprint(driver, email):
    if not isinstance(email, str):
        return None
    email = email.strip().translate(str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"))
    if len(email.encode()) > 320 or not re.fullmatch(r"[^@\s<>()\[\]\x00-\x1f\x7f]+@[^@\s<>()\[\]\x00-\x1f\x7f]+", email):
        return None
    return hashlib.sha256(("pocketcrew-identity-v1\0" + driver + "\0" + email).encode()).hexdigest()


def profiles(driver):
    yield "default", {}
    if driver == "agy":
        for path in sorted((HOME / ".t3/userdata/providers/antigravity").glob("*/usage-home")):
            if not path.is_symlink() and (path / ".gemini/antigravity-cli").is_dir():
                yield opaque(path), dict(HOME=str(path), USERPROFILE=str(path))
    if driver in ("claude", "codex"):
        key = "CLAUDE_CONFIG_DIR" if driver == "claude" else "CODEX_HOME"
        for path in sorted(HOME.glob("." + driver + "-*")):
            if not path.is_dir() or path.is_symlink() or not re.fullmatch(r"\.[\w-]+", path.name):
                continue
            if re.search(r"backup|bak|old|tmp|cache|worktree|plugin|web|log|session|sdk|bin|install", path.name, re.I):
                continue
            yield opaque(path), {key: str(path)}


def opaque(path):
    return hashlib.sha256(path.relative_to(HOME).as_posix().encode()).hexdigest()[:20]


def stop(process):
    if process.poll() is None:
        try:
            if WINDOWS:
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def invoke(command, env, deadline, exchange=None):
    remaining = deadline - time.monotonic()
    if remaining < 1:
        raise TimeoutError()
    with subprocess.Popen(command, env=env, cwd=HOME, stdin=subprocess.PIPE if exchange else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL if exchange else subprocess.STDOUT,
                          start_new_session=not WINDOWS,
                          creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0) as process:
        timer = threading.Timer(min(18, remaining), stop, args=(process,))
        timer.start()
        try:
            if exchange:
                return exchange(process.stdin, process.stdout)
            data = process.stdout.read(524289)
            if len(data) > 524288:
                raise ValueError()
            return process.wait(), data.decode("utf-8")
        finally:
            if process.stdin:
                try:
                    process.stdin.close()
                except OSError:
                    pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                stop(process)
            timer.cancel()


def session(row, driver, email):
    key = fingerprint(driver, email)
    if key:
        row.update(identity=key, state="in")
    return key


def claude(call, row):
    code, data = call(["auth", "status", "--json"])
    info = json.loads(data)
    if info.get("loggedIn") is False:
        row["state"] = "out"
    elif not code and info.get("loggedIn") is True and info.get("authMethod") == "claude.ai":
        session(row, "claude", info.get("email"))


def window(pool, name, remaining, reset):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", name):
        raise ValueError()
    if type(remaining) not in (float, int) or not 0 <= remaining <= 1:
        raise ValueError()
    if isinstance(reset, str) and reset:
        stamp = datetime.fromisoformat(reset.replace("Z", "+00:00"))
        reset = int(stamp.timestamp()) if stamp.tzinfo else None
    if type(reset) is not int or reset <= 0:
        reset = None
    return dict(pool=pool, name=name, remaining=remaining, reset=reset)


def agy(call, row, cache=None):
    code, login = call(["login", "--status"])
    if code == 1:
        row["state"] = "out"
        return
    matches = re.findall(r"^Signed in as <?([^<>\s]+)", login, re.M | re.I)
    key = fingerprint("agy", matches[0]) if len(matches) == 1 else None
    if code or not key:
        return
    if cache is not None and key in cache:
        row.update(identity=key, state="in", windows=cache[key])
        return
    code, data = call(["usage", "--json"])
    if call(["login", "--status"]) != (0, login):
        return
    session(row, "agy", matches[0])
    if code:
        return
    usage = json.loads(data)
    if usage.get("status", "").lower() != "success" or usage["command"]["name"] != "usage":
        return
    values = []
    for group in usage["command"]["data"]["groups"]:
        pool = group["name"].strip()
        if re.fullmatch(r"[a-zA-Z0-9 ._+()&-]{1,64}", pool):
            for b in group["buckets"]:
                values.append(window(pool, b["window"], b["remaining_fraction"], b.get("reset_time")))
    row["windows"] = values
    if values and cache is not None:
        cache[key] = values


def codex(call, row):
    code, text = call(["login", "status"])
    if code or "chatgpt" not in text.lower():
        if "not logged in" in text.lower():
            row["state"] = "out"
        return

    def read(stdin, stdout):
        def request(sequence, method, params):
            stdin.write((json.dumps(dict(id=sequence, method=method, params=params)) + "\n").encode())
            stdin.flush()
            for _ in range(64):
                response = json.loads(stdout.readline(524289))
                if response.get("id") == sequence:
                    return response.get("result")
            raise ValueError()

        request(1, "initialize", dict(clientInfo=dict(name="pocketcrew", title="PocketCrew", version="1.0")))
        stdin.write(b'{"method":"initialized"}\n')
        account = request(2, "account/read", dict(refreshToken=False))["account"]
        if not account or account["type"] != "chatgpt":
            return
        limits = request(3, "account/rateLimits/read", None)
        if request(4, "account/read", dict(refreshToken=False))["account"] != account:
            return
        if not session(row, "codex", account.get("email")) or not limits:
            return
        main = (limits.get("rateLimitsByLimitId") or {}).get("codex") or limits["rateLimits"]
        if main.get("limitId") not in (None, "codex"):
            return
        values = []
        for key in ("primary", "secondary"):
            bucket = main.get(key)
            if bucket:
                mins = bucket.get("windowDurationMins")
                name = {300: "5h", 10080: "weekly"}.get(mins, str(mins) + "m" if type(mins) is int else key)
                values.append(window("*", name, (100 - bucket["usedPercent"]) / 100, bucket.get("resetsAt")))
        row["windows"] = values

    call(["app-server", "--stdio"], read)


def collect():
    paths = search_path()
    env = {k: v for k, v in os.environ.items() if k.upper() in FIELDS}
    env.update(PATH=os.pathsep.join(map(str, paths)), NO_COLOR="1", DISABLE_AUTOUPDATER="1",
               AGY_CLI_DISABLE_AUTO_UPDATE="true", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
    deadline = time.monotonic() + 84
    rows = []
    cache = {}
    for driver, check in (("claude", claude), ("codex", codex), ("agy", lambda call, row: agy(call, row, cache)), ("grok", None)):
        binary = command(driver, paths)
        for profile, changes in profiles(driver):
            row = dict(driver=driver, profile=profile, state="unknown" if binary else "unavailable",
                       identity=None, windows=[])
            if binary and check:
                try:
                    check(lambda args, exchange=None: invoke(binary + args, dict(env, **changes), deadline, exchange), row)
                except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, subprocess.SubprocessError):
                    pass
            rows.append(row)
            if not binary or len(rows) >= 64:
                break
        if len(rows) >= 64:
            break
    return dict(name=socket.gethostname(), os=OS, rows=rows)


if __name__ == "__main__":
    print(json.dumps(collect(), allow_nan=False))
