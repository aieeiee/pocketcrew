import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import subprocess
import time


def require(ok):
    if not ok:
        raise ValueError("invalid input")


def distinct(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def file_path(value):
    path = Path(value)
    require(path.is_absolute() and path.is_file())
    return path.resolve(strict=True)


def executable(value):
    path = file_path(shutil.which(value) if value in ("python", "python3", "ssh") else value)
    require(os.access(path, os.X_OK) and (os.name != "nt" or path.suffix.lower() == ".exe"))
    return str(path)


def prepare(config):
    raw = config.read_bytes()
    require(len(raw) <= 65536)
    cfg = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=distinct)
    require(set(cfg) == {"registry", "probe", "binary", "devices"})
    registry = file_path(cfg["registry"])
    require(Path(cfg["binary"]).is_absolute())
    binary = executable(cfg["binary"])
    probe = file_path(cfg["probe"]).read_bytes()
    require(0 < len(probe) <= 262144)
    compile(probe, "<probe>", "exec")
    devices = cfg["devices"]
    require(isinstance(devices, list) and 1 <= len(devices) <= 256)
    seen, routes, peers, jobs = set(), set(), set(), []
    word = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
    for device in devices:
        require(set(device) - {"ssh", "peer"} == {"id", "name", "python"})
        peer = device.get("peer")
        if "peer" in device:
            require(re.fullmatch(r"(?:[0-9a-f]{32}){1,2}", peer) and peer not in peers)
            peers.add(peer)
        key, name, python = device["id"], device["name"], device["python"]
        require(word.fullmatch(key) and key.lower() not in seen)
        require(name.isprintable() and name == name.strip() and 1 <= len(name) <= 128)
        seen.add(key.lower())
        route = device.get("ssh", "")
        if "ssh" in device:
            require(word.fullmatch(route) and python in ("python", "python3"))
            cmd = [executable("ssh"), "-T", "-a", "-x", "-oBatchMode=yes",
                   "-oStrictHostKeyChecking=yes", "-oConnectTimeout=7", "-oClearAllForwardings=yes",
                   "-oControlMaster=no", "-oControlPath=none", "-oPermitLocalCommand=no",
                   "-oUpdateHostKeys=no", route, python]
        else:
            require(python in ("python", "python3") or Path(python).is_absolute())
            cmd = [executable(python)]
        require(route.lower() not in routes)
        routes.add(route.lower())
        jobs.append((key, name, cmd + ["-I", "-B", "-"], peer))
    return registry, binary, probe, jobs


@contextmanager
def exclusive(registry):
    with registry.with_name(registry.name + ".account-sync.lock").open("a+b") as handle:
        if not handle.tell():
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise BlockingIOError from exc
        yield


def invoke(args, data, cwd, seconds, capture):
    return subprocess.run(args, cwd=cwd, input=data, timeout=seconds, check=True,
                          stderr=subprocess.DEVNULL,
                          stdout=subprocess.PIPE if capture else subprocess.DEVNULL).stdout


def invoke_script(job, script, cwd, args=()):
    args = list(args)
    require(len(args) <= 32 and all(re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", arg) for arg in args))
    return invoke(job[2] + args, script, cwd, 110, True)


def observe(job, probe, cwd):
    key, name, _, peer = job
    report = dict(device=key, name=name, at=int(time.time()), os="unknown", rows=[], offline=True)
    if peer is not None:
        report["peer"] = peer
    try:
        raw = invoke_script(job, probe, cwd)
        require(len(raw) <= 524288)
        payload = json.loads(raw, object_pairs_hook=distinct)
        if payload["name"].casefold() != name.casefold():
            return report, "host_changed"
        require(payload["os"] in ("windows", "linux", "macos"))
        rows = payload["rows"]
        require(isinstance(rows, list) and 0 < len(rows) <= 64)
        for row in rows:
            require(isinstance(row, dict) and row["state"] in ("in", "out", "unknown", "unavailable"))
        partial = any(row["state"] == "unknown" for row in rows)
        report.update(os=payload["os"], rows=rows, offline=False)
        return report, "partial" if partial else "ok"
    except subprocess.TimeoutExpired:
        return report, "timeout"
    except subprocess.CalledProcessError as error:
        return report, "offline" if error.returncode == 255 else "probe_error"
    except (OSError, KeyError, AttributeError, TypeError, ValueError, RecursionError):
        return report, "invalid"


def meters(config, jobs):
    file = config.with_suffix(".meters.json")
    if not file.is_file():
        return {}, b""
    routes = json.loads(file.read_text(encoding="utf-8-sig"), object_pairs_hook=distinct)
    require(isinstance(routes, dict) and set(routes) <= {job[0] for job in jobs})
    for profiles in routes.values():
        require(isinstance(profiles, dict) and len(profiles) <= 8)
        for profile, cwd in profiles.items():
            require(re.fullmatch(r"\.claude(?:-[A-Za-z0-9_-]+)?", profile))
            require(isinstance(cwd, str) and 1 <= len(cwd) <= 1024 and cwd.isprintable())
    source = Path(__file__).with_name("claude_meter.py").read_bytes()
    compile(source, "<meter>", "exec")
    return routes, source


def recent_usage(registry):
    if not registry.stat().st_size:
        return set()
    db = sqlite3.connect(registry.as_uri()+"?mode=ro", uri=True, timeout=3)
    try:
        now = int(time.time())
        return {key for key, windows in db.execute("""
            SELECT o.identity,q.windows FROM observed_logins o
            JOIN slots s ON s.seq=o.slot JOIN quota_samples q ON q.slot=o.slot
            WHERE s.provider_key='claude' AND q.at BETWEEN ? AND ?
            AND q.at=(SELECT MAX(at) FROM quota_samples WHERE slot=o.slot)
            """, (now-600, now))
            if any(row.get("name") == "weekly" and (row.get("reset") or 0)>now for row in json.loads(windows))}
    except (sqlite3.Error, ValueError, TypeError, AttributeError):
        return set()
    finally:
        db.close()


def measure(job, report, routes, source, registry, binary, reserve=lambda identity: True):
    verified = {row["profile"]: row["identity"] for row in report["rows"]
                if row["driver"] == "claude" and row["state"] == "in"}
    attempted, received, deferred = set(), 0, 0
    for profile, cwd in routes.get(job[0], {}).items():
        profile_id = "default" if profile == ".claude" else hashlib.sha256(profile.encode()).hexdigest()[:20]
        identity = verified.get(profile_id)
        if not identity or identity in attempted:
            continue
        key = hashlib.sha256((job[0] + "|" + identity).encode()).hexdigest()[:32]
        delay = registry.with_name(registry.name + ".retry-" + key)
        if (delay.is_file() and 0 < delay.stat().st_mtime - time.time() <= 3601) or not reserve(identity):
            deferred += 1
            continue
        attempted.add(identity)
        argv = ["meter", profile, job[1], cwd]
        script = ("import sys\nsys.argv=" + ascii(argv) + "\n").encode() + source
        try:
            at = int(time.time())
            raw = invoke(job[2], script, registry.parent, 48, True)
            require(len(raw) <= 8192)
            packet = json.loads(raw, object_pairs_hook=distinct)
            require(packet["identity"] == identity and set(packet) == {"identity", "windows"})
            packet.update(device=job[0], at=at)
            invoke([binary, "sample", str(registry)], json.dumps(packet, allow_nan=False).encode(),
                   registry.parent, 25, False)
            received += 1
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
            retry = time.time()+3600
            delay.touch()
            os.utime(delay, (retry, retry))
            continue
    return dict(attempted=len(attempted), received=received, deferred=deferred)


def sync(config, dry_run):
    registry, binary, probe, jobs = prepare(config)
    routes, source = meters(config, jobs)
    cwd = registry.parent
    guard = threading.Lock()

    def reserve(identity):
        with guard:
            if identity in sampled:
                return False
            sampled.add(identity)
            return True

    def process(job):
        report, status = observe(job, probe, cwd)
        usage = None
        if not dry_run:
            try:
                data = json.dumps(report, allow_nan=False).encode()
                invoke([binary, "ingest", str(registry)], data, cwd, 25, False)
                if routes and not report["offline"]:
                    usage = measure(job, report, routes, source, registry, binary, reserve)
            except (OSError, subprocess.SubprocessError, ValueError):
                status = "ingest_failed"
        return dict(device=report["device"], name=report["name"], profiles=len(report["rows"]), meters=usage,
                    verified=sum(row["state"] == "in" for row in report["rows"]), status=status)

    with exclusive(registry), ThreadPoolExecutor(max_workers=3) as pool:
        sampled = recent_usage(registry) if routes and not dry_run else set()
        results = list(pool.map(process, jobs))
        if not dry_run:
            health = registry.with_name(registry.name + ".sync.json")
            staging = health.with_suffix(".new")
            staging.write_text(json.dumps(dict(at=int(time.time()), devices=results)), encoding="utf8")
            staging.replace(health)
    print(json.dumps(results))
    return int(any(r["status"] not in ("ok", "partial", "offline", "timeout") for r in results))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        return sync(args.config, args.dry_run)
    except BlockingIOError:
        print("sync busy")
        return 3
    except (KeyError, ValueError, AttributeError, TypeError, OSError, SyntaxError, RecursionError):
        print("sync configuration unavailable")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
