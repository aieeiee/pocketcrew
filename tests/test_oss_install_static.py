"""Open-source install 404 regressions (#808).

An open-source user installs PocketCrew either from a fresh clone
(``./run.sh``) or from Docker (``docker compose up -d``). These tests pin
down every place where that first install used to answer 404 (or could
not even start):

- the Docker image never copied ``vendor/`` so the dashboard's Mermaid
  renderer request ``/vendor/mermaid.min.js`` returned 404;
- conventional root paths browsers / PWA probes ask for
  (``/favicon.ico``, ``/apple-touch-icon.png``) were not served and
  returned 401 before login / 404 after login;
- ``run.sh`` and ``install.sh`` were committed without the executable
  bit, so the documented ``./run.sh`` / ``./install.sh --service``
  failed with "Permission denied" on a fresh clone;
- ``run.sh`` / ``install.sh`` ignored ``GW_TOKENS_FILE`` and always wrote
  ``tokens.json`` next to the scripts, so a custom token path made the
  seeded owner token unknown to the gateway (401).
"""
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import gateway

ROOT = Path(__file__).resolve().parent.parent


def _dockerfile_copy_sources():
    """Sources named by every COPY instruction in the Dockerfile."""
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    # Join backslash-continued lines.
    text = re.sub(r"\\\n", " ", text)
    sources = []
    for line in text.splitlines():
        line = line.strip()
        if not line.upper().startswith("COPY "):
            continue
        parts = line.split()[1:]
        # COPY [--flag=...] src... dest
        parts = [p for p in parts if not p.startswith("--")]
        sources.extend(parts[:-1])
    return sources


def _simulate_docker_image(dest):
    """Materialize exactly what the Dockerfile puts into /app."""
    for src in _dockerfile_copy_sources():
        s = ROOT / src
        if s.is_dir():
            shutil.copytree(s, dest / src, dirs_exist_ok=True)
        else:
            shutil.copy2(s, dest / s.name)
    # RUN python3 make-icons.py --web-only (copies brand icons to the root)
    subprocess.run([sys.executable, str(ROOT / "make-icons.py"), "--web-only"],
                   cwd=dest, check=True, stdout=subprocess.DEVNULL)


def _image_file(image_root, path):
    """Resolve a public URL path to its file inside the simulated image."""
    aliases = getattr(gateway, "_PUBLIC_STATIC_ALIASES", {})
    path = aliases.get(path, path)
    name = path.lstrip("/")
    candidates = [image_root / name]
    if name.startswith("icon-"):
        candidates.append(image_root / "brand" / f"pocketcrew-{name}")
    for f in candidates:
        if f.is_file():
            return f
    return None


class QuietHandler(gateway.Handler):
    def log_message(self, *_args):
        pass


class OssInstallStaticTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.data_dir = self.tmp / "data"
        self.data_dir.mkdir()
        self.tokens_path = self.tmp / "tokens.json"
        self.tokens_path.write_text(json.dumps({"owner": "tok-owner"}))
        patches = (
            patch.object(gateway, "DB_PATH", self.data_dir / "gateway.db"),
            patch.object(gateway, "TOKENS_PATH", self.tokens_path),
            patch.object(gateway, "SESSION_SECRET_PATH", None),
            patch.object(gateway, "DEMO", False),
            patch.dict(os.environ, {"GW_OWNER_CIDRS": "", "GW_DATA_DIR": "",
                                    "GW_NOTIFY_CMD": "", "GW_NOTIFY_WEBHOOK": ""}),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        gateway.init_db()
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path):
        url = f"http://127.0.0.1:{self.server.server_port}{path}"
        try:
            with urlopen(Request(url), timeout=5) as res:
                return res.status, res.headers, res.read()
        except HTTPError as res:
            with res:
                return res.code, res.headers, res.read()

    # -- Docker image: every dashboard/PWA asset must exist ---------------

    def test_docker_image_serves_every_public_asset(self):
        image = self.tmp / "image"
        image.mkdir()
        _simulate_docker_image(image)

        for path in gateway.PUBLIC_STATIC:
            self.assertIsNotNone(_image_file(image, path),
                                 f"Docker image is missing {path} (404 in container)")

        # /vendor/* is routed by gateway.py's prefix handler.
        self.assertTrue((image / "vendor" / "mermaid.min.js").is_file(),
                        "Docker image is missing vendor/mermaid.min.js "
                        "(/vendor/mermaid.min.js -> 404 in container)")

    def test_dashboard_root_relative_assets_exist_in_docker_image(self):
        html = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        refs = set(re.findall(r'(?:src|href)="(/[^"#?]+)"', html))
        self.assertIn("/vendor/mermaid.min.js", refs)
        image = self.tmp / "image2"
        image.mkdir()
        _simulate_docker_image(image)
        for ref in refs:
            if ref in ("/", "/dashboard"):
                continue
            if ref.startswith("/vendor/"):
                f = image / ref.lstrip("/")
            else:
                f = _image_file(image, ref)
            self.assertIsNotNone(f, f"dashboard.html references {ref} but Docker image lacks it")
            self.assertTrue(f.is_file(), f"{ref} is not a file in the Docker image")

    def test_sw_precache_and_manifest_icons_exist_in_docker_image(self):
        sw = (ROOT / "sw.js").read_text(encoding="utf-8")
        precache = re.search(r"c\.addAll\(\[(.*?)\]\)", sw, re.S).group(1)
        paths = re.findall(r'"(/[^"]+)"', precache)
        self.assertTrue(paths)
        manifest = json.loads((ROOT / "manifest.webmanifest").read_text(encoding="utf-8"))
        paths += [i["src"] for i in manifest["icons"]]
        image = self.tmp / "image3"
        image.mkdir()
        _simulate_docker_image(image)
        for path in paths:
            if path in ("/", "/dashboard"):
                continue
            self.assertIsNotNone(_image_file(image, path),
                                 f"{path} is cached by sw.js/manifest but missing from the Docker image")

    # -- conventional root icon paths ------------------------------------

    def test_favicon_and_apple_touch_icon_are_served_publicly(self):
        brand = ROOT / "brand"
        cases = {
            "/favicon.ico": brand / "pocketcrew-icon-32.png",
            "/apple-touch-icon.png": brand / "pocketcrew-icon-180.png",
            "/apple-touch-icon-precomposed.png": brand / "pocketcrew-icon-180.png",
        }
        for path, expected in cases.items():
            status, headers, body = self.get(path)
            self.assertEqual(status, 200, path)
            self.assertEqual(headers.get("Content-Type"), "image/png", path)
            self.assertEqual(body, expected.read_bytes(), path)

    # -- installer scripts -------------------------------------------------

    def test_install_scripts_are_executable(self):
        for name in ("run.sh", "install.sh"):
            p = ROOT / name
            mode = p.stat().st_mode
            self.assertTrue(mode & stat.S_IXUSR,
                            f"{name} is not executable (./{name} -> Permission denied)")
            first = p.read_text(encoding="utf-8").splitlines()[0]
            self.assertEqual(first, "#!/usr/bin/env bash", name)

    def test_run_sh_honors_gw_tokens_file(self):
        if not shutil.which("bash"):
            self.skipTest("bash not available")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        tokens = self.tmp / "custom" / "tokens.json"
        tokens.parent.mkdir()
        repo_tokens = ROOT / "tokens.json"
        had_repo_tokens = repo_tokens.exists()
        env = {**os.environ,
               "GW_PORT": str(port), "GW_BIND": "127.0.0.1",
               "GW_DB": str(self.tmp / "runsh.db"),
               "GW_TOKENS_FILE": str(tokens),
               "GW_AUTOMATION": "0"}
        proc = subprocess.Popen(["bash", str(ROOT / "run.sh")], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        try:
            deadline = time.time() + 15
            ok = False
            while time.time() < deadline:
                try:
                    with urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                        if r.status == 200:
                            ok = True
                            break
                except Exception:
                    time.sleep(0.2)
            self.assertTrue(ok, "run.sh did not start the gateway")
            self.assertTrue(tokens.is_file(),
                            "run.sh ignored GW_TOKENS_FILE (wrote somewhere else)")
            data = json.loads(tokens.read_text())
            self.assertIn("owner", data)
            self.assertIn("coordinator", data)
            self.assertEqual(stat.S_IMODE(tokens.stat().st_mode), 0o600)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
            if not had_repo_tokens and repo_tokens.exists():
                repo_tokens.unlink()

    def test_install_sh_honors_gw_tokens_file(self):
        if not shutil.which("bash"):
            self.skipTest("bash not available")
        tokens = self.tmp / "install" / "tokens.json"
        tokens.parent.mkdir()
        repo_tokens = ROOT / "tokens.json"
        had_repo_tokens = repo_tokens.exists()
        env = {**os.environ, "GW_TOKENS_FILE": str(tokens)}
        try:
            out = subprocess.run(["bash", str(ROOT / "install.sh")], env=env,
                                 capture_output=True, text=True, timeout=20)
        finally:
            if not had_repo_tokens and repo_tokens.exists():
                repo_tokens.unlink()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(tokens.is_file(), "install.sh ignored GW_TOKENS_FILE")
        self.assertEqual(stat.S_IMODE(tokens.stat().st_mode), 0o600)
        self.assertIn(str(tokens), out.stdout)


if __name__ == "__main__":
    unittest.main()
