import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from account_sync import distinct, exclusive, invoke, prepare, require


FIELDS = ("cpu_percent", "memory_mib", "disk_mib", "commit_mib")


def measure(job, source, cwd):
    key, name, command, _ = job
    row = dict(device=key, name=name, at=int(time.time()), **dict.fromkeys(FIELDS))
    try:
        raw = invoke(command, source, cwd, 14, True)
        require(len(raw) <= 4096)
        data = json.loads(raw, object_pairs_hook=distinct)
        require(isinstance(data, dict) and set(data) == {"name", *FIELDS})
        require(isinstance(data["name"], str) and data["name"].casefold() == name.casefold())
        for field in FIELDS:
            value = data[field]
            maximum = 100 if field == "cpu_percent" else (1 << 63) - 1
            require(value is None or (type(value) is int and 0 <= value <= maximum))
        row.update({field: data[field] for field in FIELDS})
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, RecursionError):
        return row, "unavailable"
    return row, "partial" if any(row[k] is None for k in FIELDS[:3]) else "sampled"


def sync(config):
    registry, binary, _, jobs = prepare(config)
    source = Path(__file__).with_name("capacity_probe.py").read_bytes()
    require(0 < len(source) <= 65536)
    compile(source, "<capacity>", "exec")

    def submit(job):
        row, status = measure(job, source, registry.parent)
        try:
            invoke([binary, "capacity", str(registry)], json.dumps(row).encode(), registry.parent, 14, False)
        except (OSError, subprocess.SubprocessError, ValueError):
            return "write_failed"
        return status

    with exclusive(registry.with_name(registry.name + ".capacity")), ThreadPoolExecutor(max_workers=3) as pool:
        counts = Counter(pool.map(submit, jobs))
        health = dict(at=int(time.time()), total=len(jobs), **counts)
        path = registry.with_name(registry.name + ".capacity.json")
        stage = path.with_suffix(".new")
        stage.write_text(json.dumps(health), encoding="utf8")
        stage.replace(path)
    if sys.stdout is not None:
        print(json.dumps(health))
    return int(bool(counts["write_failed"]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    try:
        return sync(args.config)
    except BlockingIOError:
        return 3
    except (OSError, ValueError, TypeError, KeyError, SyntaxError, AttributeError, RecursionError):
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
