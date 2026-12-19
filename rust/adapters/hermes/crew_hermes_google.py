import argparse
import contextlib
import hashlib
import io
import json
import logging
import math
from pathlib import Path
import re
import subprocess
import sys
import time


def require(ok):
    if not ok:
        raise ValueError("unavailable")


def subject(status):
    data = status()
    require(data.get("logged_in") is True and data.get("source") == "google_ai_ultra")
    require(isinstance(data.get("sub"), str) and data["sub"])
    email = data.get("account_email") or data.get("email")
    require(isinstance(email, str) and len(email) <= 254)
    email = email.strip().lower()
    require(re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", email))
    return email, data["sub"]


def unix(stamp):
    require(stamp.utcoffset() is not None)
    return int(stamp.timestamp())


def collect(status, usage):
    before = subject(status)
    sample = usage()
    require(subject(status) == before)
    require(sample.available and sample.provider == "google-ai-ultra" and sample.source == "google")
    at = unix(sample.fetched_at)
    require(0 <= int(time.time()) - at <= 180)
    window, = sample.windows
    require(window.label == "Monthly allowance" and window.scope == "account")
    used = window.used_percent
    require(type(used) in (int, float) and math.isfinite(used) and 0 <= used <= 100)
    reset = unix(window.reset_at) if window.reset_at is not None else None
    require(reset is None or at < reset <= at + 366 * 86400)
    return dict(runtime="hermes", provider="google", subject=before[0], measured_at=at,
                windows=[dict(pool="Google AI Ultra", name="monthly",
                              remaining=round((100 - used) / 100, 6), reset=reset)])


def sanitized(report):
    safe = dict(report)
    email = safe.pop("subject")
    safe["fingerprint"] = hashlib.sha256(b"pocketcrew-identity-v1\0google\0" + email.encode()).hexdigest()
    return safe


def submit(report, args):
    require(args.monitor and args.monitor.is_absolute() and args.monitor.is_file())
    require(args.slots and args.slots.is_absolute() and args.slots.is_file())
    require(re.fullmatch(r"[0-9a-f]{32}", args.lead))
    subprocess.run([str(args.monitor), "guardian", "--slots", str(args.slots)],
                   input=json.dumps(dict(report, lead=args.lead)).encode(),
                   timeout=20, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def observe(source):
    if source:
        require(source.is_absolute() and source.is_dir())
        sys.path.insert(0, str(source))
        import hermes_bootstrap
    from providers import get_provider_profile
    profile = get_provider_profile("google-ai-ultra")
    require(profile.name == "google-ai-ultra")
    require(profile.account_usage_policy()["fetch_mode"] == "on_demand")
    return collect(profile.account_status, profile.fetch_account_usage)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stdio", action="store_true")
    mode.add_argument("--lead")
    parser.add_argument("--monitor", type=Path)
    parser.add_argument("--slots", type=Path)
    parser.add_argument("--hermes-src", type=Path)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            report = observe(args.hermes_src)
        if args.stdio:
            print(json.dumps(sanitized(report)))
        else:
            submit(report, args)
    except Exception:
        print("Hermes Google observation unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
