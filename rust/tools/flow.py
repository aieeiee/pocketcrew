"""Exercise the actual server, CLI and local Git integration with disposable data."""
import json
import os
import secrets
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

BIN = Path(os.environ.get("CREW_BIN", Path(__file__).resolve().parents[1] / "target/debug"))


def main(root):
    repo = root / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (repo / "src").mkdir()
    (repo / "Cargo.toml").write_text('[package]\nname="fixture"\nversion="0.1.0"\nedition="2024"')
    (repo / "src/lib.rs").write_text("")
    subprocess.check_call(["cargo", "generate-lockfile", "--offline"], cwd=repo)
    git("add", ".")
    git("commit", "-qm", "base")
    git("branch", "crew-integration")
    base = git("rev-parse", "HEAD")
    (repo / "src/lib.rs").write_text("#[test] fn works(){assert_eq!(2+2,4);}")
    git("commit", "-qam", "change")
    commit = git("rev-parse", "HEAD")
    users = {k: secrets.token_hex(24) for k in ["owner", "a", "b"]}
    env = dict(os.environ, CREW_HOME=str(root/"state"), CREW_PORT="0",
               CREW_TRUSTED_REPO=str(repo), CREW_USERS=json.dumps(users))

    def start():
        p = subprocess.Popen([BIN / "crew-server"], env=env, stdout=subprocess.PIPE, text=True)
        return p, p.stdout.readline().strip().split()[-1]

    def state():
        req = urllib.request.Request(url+"/state", headers={"Authorization":"Bearer "+users["owner"]})
        return json.load(urllib.request.urlopen(req, timeout=3))

    def act(actor, op, **fields):
        data = json.dumps(dict(op=op, **fields))
        cfg = dict(os.environ, CREW_TOKEN=users[actor], CREW_PORT=url.split(":")[-1])
        return json.loads(subprocess.check_output([BIN / "crew-node"], input=data, env=cfg, text=True, timeout=8))

    p, url = start()
    try:
        parent = None
        for kind in ["goal","epic","story","task"]:
            parent = act("owner","create",kind=kind,title=kind,parent=parent,deps=[])["id"]
        for actor in ["a","b"]:
            act(actor,"heartbeat",machine=actor,provider="test",remaining=60,reserve=10,reset=int(time.time())+900)
        task = act("a","claim")
        assert act("b","claim") is None
        act("a","submit",id=parent,lease=task["lease"],base=base,commit=commit)
        assert act("a","claim") is None
        review = act("b","claim")
        assert review["commit"] == commit
        act("b","review",id=review["id"],lease=review["lease"],accept=True,reason="verified")
        for _ in range(150):
            job = state()["jobs"][3]
            if job["status"] != "merge_ready":
                break
            time.sleep(.2)
        assert job["status"] == "done", job
        assert job["reason"] == git("rev-parse", "crew-integration")
        assert git("rev-parse","crew-integration^2") == commit
        if os.getenv("CHECK_MOBILE"):
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="msedge", headless=True)
                page = browser.new_page(viewport={"width":360,"height":800})
                page.goto(url)
                page.fill("#token", users["owner"])
                page.press("#token", "Enter")
                page.wait_for_selector("#board:not([hidden])",timeout=5000)
                assert "task" in page.inner_text("#tasks")
                assert page.evaluate("document.documentElement.scrollWidth<=360")
                browser.close()
                print("Mobile viewport OK")
    finally:
        p.terminate()
        p.wait(10)
    p,url = start()
    try:
        assert state()["jobs"][3] == job
    finally:
        p.terminate()
        p.wait(10)
    print("Server, worker, independent review, merge and SQLite restart OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        main(Path(tmp))
