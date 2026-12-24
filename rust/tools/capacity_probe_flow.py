import json
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import mock_open, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import capacity_probe as probe


class Checks(unittest.TestCase):
    def test_sampling(self):
        values = iter([(0, 0), (5, 100), (45, 200)])
        with patch.object(probe.time, "sleep"):
            self.assertEqual(probe.sample(lambda: next(values)), 60)

    def test_invalid_deltas(self):
        for end in [(1, 10), (0, 15), (8, 11), (1, 9)]:
            self.assertIsNone(probe.read(lambda: probe.percent((1, 10), end)))

    def test_pause(self):
        with patch.object(probe.time, "sleep"), patch.object(probe.time, "monotonic", side_effect=[0, 3]):
            self.assertIsNone(probe.read(lambda: probe.sample(lambda: (1, 2))))

    def test_linux(self):
        with patch("builtins.open", mock_open(read_data="cpu 1 2 3 4 5 6 7 8 9 10\n")):
            self.assertEqual(probe.linux_times(), (9, 36))
        with patch("builtins.open", mock_open(read_data="MemFree: 1 kB\nMemAvailable: 4096 kB\n")):
            self.assertEqual(probe.linux_memory(), (4, None))
        with patch("builtins.open", mock_open(read_data="MemFree: 1024 kB\n")):
            self.assertIsNone(probe.read(probe.linux_memory))

    def test_disk(self):
        usage = [SimpleNamespace(free=n * probe.MIB) for n in (22, 7)]
        with patch.object(probe.shutil, "disk_usage", side_effect=usage):
            self.assertEqual(probe.disk(), 7)
        with patch.object(probe.shutil, "disk_usage", side_effect=PermissionError):
            self.assertIsNone(probe.read(probe.disk))

    def test_mach(self):
        def stats(port, flavor, values, count):
            if flavor == 3:
                values[:] = (1, 2, 3, 4)
            else:
                values[0], values[1] = (37 << 32) + 64, (19 << 32) + 128
            return 0

        with patch.object(probe.c, "CDLL") as lib, patch.object(probe.c, "c_uint32", wraps=probe.c.c_uint32) as word:
            word.in_dll.return_value = 1
            api = lib.return_value
            api.mach_host_self.return_value = 2
            api.host_statistics.side_effect = stats
            api.host_statistics64.side_effect = stats
            api.host_page_size.side_effect = lambda port, ptr: setattr(ptr._obj, "value", 16384)
            self.assertEqual(probe.mach(True), (3, None))
            self.assertEqual(api.mach_port_deallocate.call_count, 1)

    def test_stdio(self):
        payload = Path(probe.__file__).read_bytes()
        result = json.loads(subprocess.check_output([sys.executable, "-I", "-B", "-"], input=payload, timeout=8))
        self.assertEqual(set(result), {"name", "cpu_percent", "disk_mib", "memory_mib", "commit_mib"})
        self.assertEqual(result["name"], socket.gethostname())
        self.assertIn(result["cpu_percent"], range(101))
        for key in ("memory_mib", "disk_mib"):
            self.assertGreaterEqual(result[key], 0)
        if sys.platform == "win32":
            self.assertGreaterEqual(result["commit_mib"], 0)
        else:
            self.assertIsNone(result["commit_mib"])


if __name__ == "__main__":
    unittest.main()
