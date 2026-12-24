import argparse
import ipaddress
import os
from pathlib import Path
import re
import subprocess
import sys
import threading


def receive(process):
    line = process.stdout.readline(210)
    if not line.endswith(b"\n"):
        raise RuntimeError("pairing channel unavailable")
    return line.strip()


def send(process, data):
    process.stdin.write(data + b"\n")
    process.stdin.flush()


def enroll(args):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", args.device):
        raise ValueError("expected a configured SSH alias")
    if not args.slots.is_absolute() or not args.slots.is_file():
        raise ValueError("select an existing absolute registry")
    if not args.binary.is_absolute() or not args.binary.is_file():
        raise ValueError("select an installed crew-pair binary")
    overlay = args.ip in ipaddress.ip_network("100.64.0.0/10")
    if overlay and not args.overlay:
        raise ValueError("overlay opt-in required")
    processes = []
    def close():
        for p in processes:
            if p.poll() is None:
                p.kill()
    timer = threading.Timer(330, close)
    timer.start()
    try:
        env = dict(os.environ, CREW_ALLOW_OVERLAY=str(int(overlay)))
        remote = ('umask 077 && CREW_ALLOW_OVERLAY=' + str(int(overlay)) +
                  ' "$HOME/.pocketcrew/bin/crew-pair" join "$HOME/.pocketcrew/data/slots.db"')
        if args.windows:
            remote = (r'cmd.exe /D /C "set CREW_ALLOW_OVERLAY=' + str(int(overlay)) +
                      r'&& .pocketcrew\bin\crew-pair.exe join %USERPROFILE%\.pocketcrew\data\slots.db"')
        guest = subprocess.Popen(["ssh","-T","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes",
                                  "-o","ConnectTimeout=100",args.device,remote],
                                 stdin=subprocess.PIPE,stdout=subprocess.PIPE)
        processes.append(guest)
        peer = receive(guest)
        lead = subprocess.Popen([args.binary,"offer",args.slots,str(args.ip)],
                                stdin=subprocess.PIPE,stdout=subprocess.PIPE,env=env)
        processes.append(lead)
        local = receive(lead)
        if not all(re.fullmatch(rb"[0-9a-f]{32}", value) for value in (peer,local)) or peer == local:
            raise RuntimeError("unknown device identity")
        send(lead,peer)
        invitation = receive(lead)
        send(guest,local)
        if invitation == b"saved":
            guest.stdin.close()
        elif invitation.startswith(b"pc1:"):
            send(guest,invitation)
            if receive(lead) != b"saved":
                raise RuntimeError("registration not confirmed")
        else:
            raise RuntimeError("unexpected invitation")
        if receive(guest) != b"saved" or guest.wait(10) or lead.wait(10):
            raise RuntimeError("device did not confirm")
        print("paired",args.device,peer[:8].decode())
    finally:
        timer.cancel()
        close()
        for p in processes:
            p.wait()


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--binary",required=True,type=Path)
    parser.add_argument("--slots",required=True,type=Path)
    parser.add_argument("--ip",required=True,type=ipaddress.IPv4Address)
    parser.add_argument("--overlay",action="store_true")
    parser.add_argument("--windows",action="store_true")
    parser.add_argument("device")
    try:
        enroll(parser.parse_args())
    except (RuntimeError,ValueError,OSError,subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
