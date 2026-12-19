import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import capacity_sync as sync


class Checks(unittest.TestCase):
    job = ("node", "Desktop", ["python", "-I", "-B", "-"], None)
    data = dict(name="desktop", cpu_percent=41, memory_mib=3192, disk_mib=20341, commit_mib=None)

    def test_valid(self):
        with patch.object(sync, "invoke", return_value=json.dumps(self.data).encode()) as invoke:
            row, status = sync.measure(self.job, b"source", Path.cwd())
            invoke.assert_called_once_with(self.job[2], b"source", Path.cwd(), 14, True)
            self.assertEqual(status, "sampled")
            self.assertEqual(row["name"], "Desktop")
            self.assertEqual(row["device"], "node")
            self.assertEqual(row["cpu_percent"], 41)
            self.assertIsNone(row["commit_mib"])

    def test_reject(self):
        for invalid in (dict(name="other"), dict(cpu_percent=101), dict(disk_mib=-1),
                        dict(commit_mib=False), dict(memory_mib=0.5), dict(extra="ignored")):
            with patch.object(sync, "invoke", return_value=json.dumps(dict(self.data, **invalid)).encode()):
                row, status = sync.measure(self.job, b"", Path.cwd())
                self.assertEqual(status, "unavailable")
                self.assertTrue(all(row[key] is None for key in sync.FIELDS))

    def test_partial(self):
        with patch.object(sync, "invoke", return_value=json.dumps(dict(self.data, memory_mib=None)).encode()):
            row, status = sync.measure(self.job, b"", Path.cwd())
            self.assertEqual(status, "partial")
            self.assertEqual(row["disk_mib"], 20341)

    def test_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            config = base/"devices.json"
            db = base/"db"
            probe = base/"probe"
            db.touch()
            probe.write_text("pass")
            cfg = dict(registry=str(db), probe=str(probe), binary=sys.executable,
                       devices=[dict(id="node", name="Desktop", python=sys.executable)])
            config.write_text(json.dumps(cfg))
            with patch.object(sync, "invoke") as invoke, patch.object(sys, "stdout", None):
                invoke.side_effect = [subprocess.TimeoutExpired("probe", 14), None]
                with sync.exclusive(db):
                    self.assertEqual(sync.sync(config), 0)
                args = invoke.call_args.args
                self.assertEqual(args[0], [str(Path(sys.executable).resolve()), "capacity", str(db)])
                self.assertTrue(all(json.loads(args[1])[k] is None for k in sync.FIELDS))
                health = json.loads((base/"db.capacity.json").read_bytes())
                self.assertEqual(health["unavailable"], 1)
                self.assertNotIn("Desktop", str(health))
                invoke.side_effect = [json.dumps(self.data).encode(), subprocess.CalledProcessError(1, "capacity")]
                self.assertEqual(sync.sync(config), 1)
                with sync.exclusive(base/"db.capacity"):
                    with self.assertRaises(BlockingIOError):
                        sync.sync(config)


if __name__ == "__main__":
    unittest.main()
