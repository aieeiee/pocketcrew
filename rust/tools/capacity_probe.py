import ctypes as c
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import time


MIB = 1024 * 1024


class Performance(c.Structure):
    _fields_ = ([("size", c.c_uint32)] +
                [(key, c.c_size_t) for key in "commit limit peak physical available cache kernel paged nonpaged page".split()] +
                [(key, c.c_uint32) for key in "handles processes threads".split()])


def windows_times():
    idle, kernel, user = c.c_uint64(), c.c_uint64(), c.c_uint64()
    if not c.windll.kernel32.GetSystemTimes(c.byref(idle), c.byref(kernel), c.byref(user)):
        raise OSError()
    return idle.value, kernel.value + user.value


def windows_memory():
    info = Performance()
    if not c.windll.psapi.GetPerformanceInfo(c.byref(info), c.sizeof(info)) or not info.page:
        raise OSError()
    return info.available * info.page // MIB, max(0, info.limit - info.commit) * info.page // MIB


def linux_times():
    with open("/proc/stat", encoding="ascii") as f:
        fields = f.readline().split()
    values = list(map(int, fields[1:9]))
    if len(values) != 8 or fields[0] != "cpu" or min(values) < 0:
        raise ValueError()
    return values[3] + values[4], sum(values)


def linux_memory():
    with open("/proc/meminfo", encoding="ascii") as f:
        fields = next(line.split() for line in f if line.startswith("MemAvailable:"))
    if fields[2] != "kB" or int(fields[1]) < 0:
        raise ValueError()
    return int(fields[1]) // 1024, None


def mach(memory):
    lib = c.CDLL("/usr/lib/libSystem.B.dylib")
    lib.mach_host_self.restype = c.c_uint32
    task = c.c_uint32.in_dll(lib, "mach_task_self_")
    port = c.c_uint32(lib.mach_host_self())
    try:
        if memory:
            values = (c.c_uint64 * 32)()
            count = c.c_uint32(64)
            size = c.c_size_t()
            if lib.host_page_size(port, c.byref(size)) or not size.value:
                raise OSError()
            if lib.host_statistics64(port, 4, values, c.byref(count)) or count.value < 4:
                raise OSError()
            pages = (values[0] & 0xffffffff) + (values[1] & 0xffffffff)
            return pages * size.value // MIB, None
        ticks = (c.c_uint32 * 4)()
        count = c.c_uint32(4)
        if lib.host_statistics(port, 3, ticks, c.byref(count)) or count.value != 4:
            raise OSError()
        return ticks[2], sum(ticks)
    finally:
        lib.mach_port_deallocate(task, port)


def percent(before, after):
    idle = after[0] - before[0]
    total = after[1] - before[1]
    if total <= 0 or not 0 <= idle <= total:
        raise ValueError()
    return (total - idle) * 100 // total


def sample(times):
    start = time.monotonic()
    first = times()
    time.sleep(.2)
    middle = times()
    time.sleep(.2)
    last = times()
    if time.monotonic() - start > 2:
        raise TimeoutError()
    return min(percent(first, middle), percent(middle, last))


def disk():
    home = Path.home()
    if os.name == "nt":
        temp = Path(os.getenv("TEMP") or os.getenv("TMP") or home / "AppData/Local/Temp")
    else:
        temp = Path(os.getenv("TMPDIR") or os.getenv("TMP") or os.getenv("TEMP") or "/tmp")
    if not temp.is_absolute():
        raise OSError()
    return min(shutil.disk_usage(path).free for path in (home, temp)) // MIB


def read(fn, fallback=None):
    try:
        return fn()
    except (OSError, ValueError, IndexError, AttributeError, RuntimeError, StopIteration, c.ArgumentError):
        return fallback


def collect():
    readers = {"win32": (windows_times, windows_memory),
               "linux": (linux_times, linux_memory),
               "darwin": (lambda: mach(False), lambda: mach(True))}
    cpu, available, commit = None, None, None
    if sys.platform in readers:
        ticks, memory = readers[sys.platform]
        cpu = read(lambda: sample(ticks))
        available, commit = read(memory, (None, None))
    return dict(name=socket.gethostname(), cpu_percent=cpu, memory_mib=available,
                disk_mib=read(disk), commit_mib=commit)


if __name__ == "__main__":
    print(json.dumps(collect()))
