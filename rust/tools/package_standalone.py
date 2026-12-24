"""Produce standalone device viewers from the verified portable payloads."""
from pathlib import Path
import argparse, hashlib, io, tarfile
import package_portable as package


def build(out, windows, macos, linux):
    payloads = {
        "PocketCrew.exe": (windows/"crew-dashboard.exe").read_bytes(),
        "macOS-arm64.tar.gz": package.posix_payload(macos, True)["crew-dashboard"],
        "Linux-x64.tar.gz": package.posix_payload(linux, False)["crew-dashboard"],
    }
    out.mkdir(parents=True, exist_ok=False)
    for name, data in payloads.items():
        if name.endswith(".exe"):
            (out/name).write_bytes(data)
            continue
        with tarfile.open(out/name,"x:gz") as archive:
            item = tarfile.TarInfo("PocketCrew")
            item.size = len(data)
            item.mode = 0o755
            archive.addfile(item,io.BytesIO(data))
        with tarfile.open(out/name,"r:gz") as archive:
            assert archive.getnames() == ["PocketCrew"]
            assert archive.extractfile("PocketCrew").read() == data
            assert archive.getmember("PocketCrew").mode == 0o755
    (out/"SHA256SUMS").write_text("".join(
        f"{hashlib.sha256((out/name).read_bytes()).hexdigest()}  {name}\n"
        for name in payloads),encoding="ascii")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("windows","macos","linux","out"):
        parser.add_argument("--"+name,type=Path,required=True)
    build(**vars(parser.parse_args()))
