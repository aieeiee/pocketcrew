"""Build local single-user archives from an explicit allowlist. Never copy a runtime database."""
import argparse
import hashlib
import io
from pathlib import Path
import tarfile
import zipfile

BASE = Path(__file__).resolve().parents[1]
PROGRAMS = ("crew-run","crew-mcp","crew-dashboard","crew-owner","crew-agy","crew-monitor")
WINDOWS = ("PocketCrew.cmd","Workers.cmd","Make-Examples.ps1")
DOC = "17-connected-workers.md"
EXTRA = ("PocketCrew-LICENSE","README.md","policy.example.json")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def common():
    return {"PocketCrew-LICENSE": (BASE/"third_party"/"PocketCrew-LICENSE").read_bytes(),
            "README.md": (BASE/"docs"/DOC).read_bytes(),
            "policy.example.json": (BASE/"tools/policy.example.json").read_bytes()}


def manifest(files):
    return "".join(f"{digest(data)}  {name}\n" for name,data in sorted(files.items())).encode()


def windows_files(folder):
    files = common()
    for name in WINDOWS:
        raw = (BASE/"tools"/name).read_bytes()
        if name.endswith(".cmd"):
            raw = raw.decode("utf-8-sig").replace("\r\n","\n").replace("\n","\r\n").encode("ascii")
        files[name] = raw
    for name in PROGRAMS:
        raw = (folder/(name+".exe")).read_bytes()
        if raw[:2]!=b"MZ":
            raise ValueError("Wrong Windows executable")
        files[name+".exe"]=raw
    return files


def posix_payload(source, apple):
    if apple:
        with tarfile.open(source,"r:gz") as tg:
            payload = {n:tg.extractfile(n).read() for n in PROGRAMS}
    else:
        payload={n:(source/n).read_bytes() for n in PROGRAMS}
    for data in payload.values():
        if apple:
            if data[:8]!=bytes.fromhex("cffaedfe0c000001"):
                raise ValueError("Expected arm64 macOS")
        elif data[:6]!=b"\x7fELF\x02\x01" or data[18:20]!=b"\x3e\x00":
            raise ValueError("Expected x86_64 Linux")
    payload.update(common())
    return payload


def archive(root, name, files):
    files["SHA256SUMS"] = manifest(files)
    filename = root.parent/(root.name+"-"+name)
    if name.endswith(".zip"):
        with zipfile.ZipFile(filename,"x",compression=zipfile.ZIP_DEFLATED) as z:
            for key,body in files.items():
                z.writestr(root.name+"/"+key,body)
        with zipfile.ZipFile(filename) as z:
            assert z.testzip() is None and len(z.namelist())==len(files)
        for key,body in files.items():
            (root/key).parent.mkdir(parents=True,exist_ok=True)
            with (root/key).open("xb") as f:
                f.write(body)
    else:
        with tarfile.open(filename,"x:gz") as z:
            for key,body in files.items():
                info=tarfile.TarInfo(root.name+"/"+key)
                info.mode=0o755 if key in PROGRAMS else 0o644
                info.size=len(body)
                z.addfile(info,io.BytesIO(body))
        with tarfile.open(filename,"r:gz") as z:
            assert len(z.getmembers())==len(files)
            for key,body in files.items():
                member=z.getmember(root.name+"/"+key)
                assert member.isfile() and z.extractfile(member).read()==body
                if key in PROGRAMS:
                    assert member.mode & 0o111 == 0o111
    print(digest(filename.read_bytes()),filename.name)


def build(args):
    root=args.out.resolve()
    if root.exists():
        raise FileExistsError("Choose a new distribution path. Existing profile and releases are preserved.")
    payloads=[("win-x64.zip",windows_files(args.windows)),
              ("macos-arm64.tar.gz",posix_payload(args.macos,True)),
              ("linux-x64.tar.gz",posix_payload(args.linux,False))]
    if any(root.with_name(root.name+"-"+name).exists() for name,_ in payloads):
        raise FileExistsError("Choose a fresh distribution name")
    root.mkdir(parents=True)
    nodes={}
    for label,files in payloads[1:]:
        name="nodes/"+label.removesuffix(".tar.gz")+"/crew-run"
        nodes[name]=files["crew-run"]
        nodes[name+".sha256"]=digest(nodes[name]).encode()
    for name,files in payloads:
        files.update(nodes)
        archive(root,name,files)


if __name__=="__main__":
    if not __debug__:
        raise RuntimeError("Re-run without -O")
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--windows",type=Path,required=True)
    p.add_argument("--macos",type=Path,required=True,help="tar.gz containing the five native executables")
    p.add_argument("--linux",type=Path,required=True)
    build(p.parse_args())
