"""Opt-in discovery smoke. No prompts, profile edits, or production slot writes."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import argparse
import json
import tempfile
import sqlite3
from dashboard_flow import browser_api, rpc


def check(folder, host):
    with tempfile.TemporaryDirectory(prefix="device-flow-") as temp:
        desk, slots = Path(temp)/"desk.db", Path(temp)/"slots.db"
        with browser_api(folder, desk, slots) as api:
            api({"host": "-bad"}, 400, path="/api/discover")
            api({"host": host}, 403, "null", "/api/discover")
            api({"host": None}, 400, path="/api/install")
            assert not api(path="/api/devices")["devices"]
            dev = api({"host": host}, path="/api/discover")["device"]
            assert dev["host"] == host and len(dev["id"]) == 32
            assert api(path="/api/devices")["devices"] == [dev]
            assert not api()["slots"]
            for s in dev["sessions"]:
                assert set(s) == {"id","driver","profile","state","source","at"}
            print("PASS discovery", dev["os"], dev["arch"],
                  [(p["driver"],p["signed_in"],bool(p["account"])) for p in dev["providers"]],
                  dict(Counter(s["state"] for s in dev["sessions"])), flush=True)
            assert '"identity"' not in json.dumps(dev)
            api(dict(id=dev["id"], driver="unknown"),409,path="/api/connect")
            if dev["providers"]:
                item=next((p for p in dev["providers"] if p["account"]),dev["providers"][0])
                body=dict(id=dev["id"],driver=item["driver"],profile=item["profile"])
                def connect(_):
                    return api(body,path="/api/connect")["slot"]
                with ThreadPoolExecutor(max_workers=2) as pool:
                    a,b=pool.map(connect,range(2))
                assert a == b and a["number"] == 1 and len(api()["slots"]) == 1
                if item["account"]:
                    con=sqlite3.connect(slots)
                    con.execute("UPDATE device_pins SET identity=?",("f"*64,))
                    con.commit()
                    con.close()
                    assert any(p["changed"] for p in api(path="/api/devices")["devices"][0]["providers"])
                api({"key":a},path="/api/unbind")
                api(dict(key=a,endpoint=dict(driver=item["driver"],profile=item["profile"],host=host)),path="/api/bind")
                assert connect(None)==a
                print("PASS duplicate click, unbind and rebind",flush=True)
            assert rpc(folder,desk,slots,[("devices",{})])[0]=={"devices":api(path="/api/devices")["devices"]}
            assert rpc(folder,desk,slots,[("devices",{})],role="worker")==[-32602]
            print("PASS lead MCP inventory",flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--bin",type=Path,required=True)
    p.add_argument("--host")
    args=p.parse_args()
    check(args.bin.resolve(),args.host)
