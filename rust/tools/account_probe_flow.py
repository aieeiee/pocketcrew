import io
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import account_probe as probe


def run():
    email = "demo@example.org"
    assert probe.fingerprint("agy", email) == probe.fingerprint("agy", email.upper())
    assert probe.fingerprint("agy", email) != probe.fingerprint("claude", email)
    assert not probe.fingerprint("agy", "invalid")
    login = "Signed in as "+email
    usage = json.dumps(dict(status="SUCCESS", command=dict(name="usage", data=dict(groups=[
        dict(name="New Group", buckets=[dict(window="weekly", remaining_fraction=.75,
                                             reset_time="2031-01-02T03:04:05Z")])]))))
    row = {}
    calls = iter([(0, login), (0, usage), (0, "Signed in as other@example.org")])
    probe.agy(lambda args: next(calls), row)
    assert not row
    calls = iter([(0, login), (0, usage), (0, login), (0, login)])
    cache = {}
    probe.agy(lambda args: next(calls), row, cache)
    second = {}
    probe.agy(lambda args: next(calls), second, cache)
    assert second == row and row["windows"][0]["remaining"] == .75
    assert email not in json.dumps(row)
    api = {}
    probe.claude(lambda args: (0, json.dumps(dict(loggedIn=True, authMethod="api_key_helper"))), api)
    assert not api

    def codex(after):
        def cli(args, exchange=None):
            if not exchange:
                return 0, "Logged in with ChatGPT"
            account = dict(type="chatgpt", email=email)
            limits = dict(primary=dict(windowDurationMins=10080, usedPercent=100, resetsAt=2000000000))
            replies = [{}, dict(account=account), dict(rateLimits=limits), dict(account=dict(account, email=after))]
            stdout = io.BytesIO(b"".join((json.dumps(dict(id=i, result=v))+"\n").encode()
                                        for i, v in enumerate(replies, 1)))
            stdin = io.BytesIO()
            exchange(stdin, stdout)
            assert all(not m["params"]["refreshToken"] for m in map(json.loads, stdin.getvalue().splitlines())
                       if m["method"] == "account/read")
        result = {}
        probe.codex(cli, result)
        return result

    assert codex(email)["windows"] == [dict(pool="*", name="weekly", remaining=0, reset=2000000000)]
    assert not codex("other@example.org")
    print("PASS provider identity, changed accounts, deduplication, API helper, pool discovery and exhaustion")


if __name__ == "__main__":
    run()
