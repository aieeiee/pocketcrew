import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

PIN = "4536f819d2de3c727d8c206e1933fb215aff6a1f"


def main(repo):
    with tempfile.TemporaryDirectory(prefix="pocketcrew-upstream-") as tmp:
        root = Path(tmp)
        for name in ("gateway.py", "templates.py", "dashboard.html", "tests/smoke_test.py"):
            dest = root / name
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(subprocess.check_output(["git", "-C", repo, "show", f"{PIN}:{name}"]))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GW_", "PYTHON"))}
        env.update(PYTHONUTF8="1", NO_PROXY="127.0.0.1")
        # Override only the test module's fixed port before invoking the upstream test.
        runner = """import sys
sys.path.insert(0, "tests")
import smoke_test as smoke
smoke.PORT = int(sys.argv[1])
smoke.URL = f"http://127.0.0.1:{smoke.PORT}"
smoke.main()
smoke.PORT = int(sys.argv[1]) - 1
smoke.demo_test()
"""
        subprocess.run([sys.executable, "-c", runner, str(port)], cwd=root, env=env, check=True)


if __name__ == "__main__":
    main(sys.argv[1])
