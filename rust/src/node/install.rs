//! Explicit, first-time installation of a bundled node. No remote input is
//! interpolated into a command, and the new executable is never started here.
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    io::{Read, Write},
    path::Path,
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

const MAX_BINARY: u64 = 96 * 1024 * 1024;
/// Only NodeMissing permits an explicit install action. Never serialize stderr,
/// shell output, paths or connection details from a failed SSH request.
#[derive(Clone, Copy, Debug, Eq, PartialEq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Diagnosis {
    NodeMissing,
    NodePresent,
    PythonMissing,
    PlatformUnsupported,
    BundleInvalid,
    SshUnavailable,
    Timeout,
    CustomPath,
    InstallFailed,
    InstallUnconfirmed,
}
use Diagnosis::*;

// An inaccessible directory or a broken symlink cannot establish absence.
const PLATFORM: &str = r#"p="$HOME/.pocketcrew/bin/crew-run"
case "$HOME" in /*) ;; *) exit 1 ;; esac
for dir in "$HOME" "$HOME/.pocketcrew" "$HOME/.pocketcrew/bin"; do
    if test -L "$dir"; then exit 1; fi
    if test -e "$dir" && ! (test -d "$dir" && test -x "$dir"); then exit 1; fi
done
if test -e "$p" || test -L "$p"; then echo present
elif ! test -x /usr/bin/python3; then echo missing-python
else
    os=$(/usr/bin/uname -s) && arch=$(/usr/bin/uname -m) || exit 1
    case "$os" in
        Darwin|Linux) printf '%s\n%s\n' "$os" "$arch" ;;
        *) echo unsupported ;;
    esac
fi"#;

// Keep the program literal and send all variable bytes through stdin. Both
// the staged file and the published name refer to the same verified inode.
const PUBLISH: &str = r#"exec /usr/bin/python3 -I -S -c '
import hashlib, os, sys
def require(ok):
    if not ok:
        raise SystemExit(1)
data = sys.stdin.buffer
platform = {("Darwin", "arm64"): b"macos-arm64", ("Linux", "x86_64"): b"linux-x64"}
host = os.uname()
require(data.readline(32) == platform[(host.sysname, host.machine)] + b"\n")
expected = data.read(32)
limit = 96 * 1024 * 1024
payload = data.read(limit + 1)
require(0 < len(payload) <= limit and hashlib.sha256(payload).digest() == expected)
os.umask(0o077)
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
home = os.environ["HOME"]
require(os.path.isabs(home))
root = os.open(home, flags)
for part in (".pocketcrew", "bin"):
    parent = os.fstat(root)
    require(parent.st_uid == os.geteuid() and not parent.st_mode & 0o022)
    try:
        os.mkdir(part, 0o700, dir_fd=root)
    except FileExistsError:
        pass
    child = os.open(part, flags, dir_fd=root)
    os.close(root)
    root = child
folder = os.fstat(root)
require(folder.st_uid == os.geteuid() and not folder.st_mode & 0o022)
tmp = ".crew-install-" + os.urandom(16).hex()
fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root)
try:
    with os.fdopen(fd, "w+b") as f:
        require(f.write(payload) == len(payload))
        del payload
        f.flush()
        os.fchmod(fd, 0o700)
        os.fsync(fd)
        f.seek(0)
        actual = hashlib.sha256(f.read(limit + 1))
        require(actual.digest() == expected)
        os.link(tmp, "crew-run", src_dir_fd=root, dst_dir_fd=root, follow_symlinks=False)
        published = os.stat("crew-run", dir_fd=root, follow_symlinks=False)
        require(os.path.samestat(published, os.fstat(fd)))
finally:
    os.unlink(tmp, dir_fd=root)
    os.close(root)
print(actual.hexdigest())
'"#;

fn platform(reply: &[u8]) -> Result<&'static str, Diagnosis> {
    match reply {
        b"Darwin\narm64\n" => Ok("macos-arm64"),
        b"Linux\nx86_64\n" => Ok("linux-x64"),
        b"present\n" => Err(NodePresent),
        b"missing-python\n" => Err(PythonMissing),
        b"unsupported\n" => Err(PlatformUnsupported),
        _ => {
            let arch = reply
                .strip_prefix(b"Darwin\n")
                .or_else(|| reply.strip_prefix(b"Linux\n"))
                .and_then(|s| s.strip_suffix(b"\n"));
            if arch.is_some_and(|a| {
                !a.is_empty()
                    && a.iter()
                        .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(b))
            }) {
                Err(PlatformUnsupported)
            } else {
                Err(SshUnavailable)
            }
        }
    }
}

fn checked(path: &Path, directory: bool) -> Result<(), Diagnosis> {
    let info = fs::symlink_metadata(path).map_err(|_| BundleInvalid)?;
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if info.file_attributes() & 0x400 != 0 {
            return Err(BundleInvalid);
        }
    }
    if info.is_symlink()
        || if directory {
            !info.is_dir()
        } else {
            !info.is_file()
        }
    {
        return Err(BundleInvalid);
    }
    Ok(())
}

fn bundle(root: &Path, target: &str) -> Result<(Vec<u8>, String), Diagnosis> {
    let nodes = root.join("nodes");
    let dir = nodes.join(target);
    checked(&nodes, true)?;
    checked(&dir, true)?;
    let read = |name: &str, limit: u64| -> Result<Vec<u8>, Diagnosis> {
        let path = dir.join(name);
        checked(&path, false)?;
        let mut data = Vec::new();
        fs::File::open(path)
            .and_then(|f| f.take(limit + 1).read_to_end(&mut data))
            .map_err(|_| BundleInvalid)?;
        if data.is_empty() || data.len() as u64 > limit {
            return Err(BundleInvalid);
        }
        Ok(data)
    };
    let sidecar = read("crew-run.sha256", 66)?;
    let hex = sidecar
        .strip_suffix(b"\r\n")
        .or_else(|| sidecar.strip_suffix(b"\n"))
        .unwrap_or(&sidecar);
    if hex.len() != 64 || !hex.iter().all(u8::is_ascii_hexdigit) {
        return Err(BundleInvalid);
    }
    let bytes = read("crew-run", MAX_BINARY)?;
    let digest = Sha256::digest(&bytes);
    let expected = format!("{digest:x}");
    if !hex.eq_ignore_ascii_case(expected.as_bytes()) {
        return Err(BundleInvalid);
    }
    let mut payload = Vec::with_capacity(target.len() + 33 + bytes.len());
    payload.extend_from_slice(target.as_bytes());
    payload.push(b'\n');
    payload.extend_from_slice(&digest);
    payload.extend_from_slice(&bytes);
    Ok((payload, expected))
}

fn exchange(mut cmd: Command, data: Vec<u8>, timeout: Duration) -> Result<Vec<u8>, Diagnosis> {
    let deadline = Instant::now() + timeout;
    let mut child = cmd
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| SshUnavailable)?;
    let mut input = child.stdin.take().unwrap();
    let output = child.stdout.take().unwrap();
    let (send, recv) = mpsc::sync_channel(1);
    let result = (|| {
        thread::Builder::new()
            .spawn(move || {
                let mut reply = Vec::new();
                let sent = input.write_all(&data);
                drop(input);
                let received = sent.and_then(|_| output.take(257).read_to_end(&mut reply));
                let _ = send.send(received.map(|_| reply));
            })
            .map_err(|_| SshUnavailable)?;
        let reply = recv
            .recv_timeout(deadline.saturating_duration_since(Instant::now()))
            .map_err(|e| match e {
                mpsc::RecvTimeoutError::Timeout => Timeout,
                mpsc::RecvTimeoutError::Disconnected => SshUnavailable,
            })?
            .map_err(|_| SshUnavailable)?;
        if reply.len() > 256 {
            return Err(SshUnavailable);
        }
        loop {
            if let Some(status) = child.try_wait().map_err(|_| SshUnavailable)? {
                return if status.success() {
                    Ok(reply)
                } else {
                    Err(SshUnavailable)
                };
            }
            if Instant::now() >= deadline {
                return Err(Timeout);
            }
            thread::sleep(Duration::from_millis(20));
        }
    })();
    if result.is_err() && child.kill().is_ok() {
        let _ = child.wait();
    }
    result
}

fn prepare(host: &str) -> Result<(Vec<u8>, String), Diagnosis> {
    crate::devices::trusted(host).map_err(|_| SshUnavailable)?;
    if env::var_os("CREW_REMOTE_BIN").is_some() {
        return Err(CustomPath);
    }
    let mut check = super::ssh_base(host, false).map_err(|_| SshUnavailable)?;
    check.arg(PLATFORM);
    let target = platform(&exchange(check, Vec::new(), Duration::from_secs(15))?)?;
    let exe = env::current_exe().map_err(|_| BundleInvalid)?;
    bundle(exe.parent().ok_or(BundleInvalid)?, target)
}

/// Read-only follow-up to failed inventory. Probe only the selected SSH alias.
pub fn diagnose(host: &str) -> Diagnosis {
    prepare(host).map_or_else(|error| error, |_| NodeMissing)
}

fn confirm_upload(reply: Result<Vec<u8>, Diagnosis>, expected: &str) -> Result<(), Diagnosis> {
    match reply {
        Ok(bytes) if bytes == format!("{expected}\n").as_bytes() => Ok(()),
        Ok(_) | Err(Timeout) => Err(InstallUnconfirmed),
        Err(_) => Err(InstallFailed),
    }
}

pub fn install_diagnosed(host: &str) -> Result<(), Diagnosis> {
    // Never rely on a previous browser check. Recheck before upload and use
    // an atomic no-overwrite link even if another installer won the race.
    let (data, expected) = prepare(host)?;
    let mut upload = super::ssh_base(host, false).map_err(|_| SshUnavailable)?;
    upload.arg(PUBLISH);
    confirm_upload(exchange(upload, data, Duration::from_secs(60)), &expected)
}

pub fn install(host: &str) -> Result<(), String> {
    install_diagnosed(host).map_err(|reason| {
        match reason {
            NodePresent => "A node is already present. Existing files are never replaced",
            PythonMissing => "Remote /usr/bin/python3 required to install a node",
            PlatformUnsupported => "No bundled node for this operating system and architecture",
            BundleInvalid => "Bundled node missing or checksum invalid",
            SshUnavailable => "SSH connection unavailable",
            Timeout => "Remote check timed out",
            CustomPath => "Node installation disabled when CREW_REMOTE_BIN is set",
            InstallUnconfirmed => "Remote node installation could not be confirmed",
            NodeMissing | InstallFailed => "Node installation failed. Check remote permissions",
        }
        .to_owned()
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    struct Trial(PathBuf);

    impl Trial {
        fn new(name: &str) -> Self {
            let path =
                env::temp_dir().join(format!("crew-install-test-{}-{name}", std::process::id()));
            fs::create_dir(&path).unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
            }
            Self(path)
        }
        fn write(&self, target: &str) -> PathBuf {
            let folder = self.0.join("nodes").join(target);
            fs::create_dir_all(&folder).unwrap();
            let bytes = b"synthetic payload";
            fs::write(folder.join("crew-run"), bytes).unwrap();
            fs::write(
                folder.join("crew-run.sha256"),
                format!("{:X}\r\n", Sha256::digest(bytes)),
            )
            .unwrap();
            folder
        }
    }

    impl Drop for Trial {
        fn drop(&mut self) {
            if self.0.parent() == Some(env::temp_dir().as_path()) && checked(&self.0, true).is_ok()
            {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
    }

    #[test]
    fn only_exact_platform_responses_select_a_bundle() {
        assert_ne!(
            platform(b"Linux\narm64\n").unwrap_err(),
            platform(b"banner\nLinux\narm64\n").unwrap_err()
        );
        assert_eq!(platform(b"Darwin\narm64\n").unwrap(), "macos-arm64");
        assert_eq!(platform(b"Linux\nx86_64\n").unwrap(), "linux-x64");
        assert_eq!(platform(b"present\n").unwrap_err(), NodePresent);
        for reply in [
            "Darwin\nx86_64\n",
            "Linux\narm64\n",
            "Linux\nx86_64\nextra",
            "missing-python\n",
            "",
        ] {
            assert!(platform(reply.as_bytes()).is_err());
        }
        assert_eq!(PUBLISH.matches('\'').count(), 2);
    }

    #[test]
    fn diagnoses_are_sanitized_and_fail_closed() {
        for (reply, reason) in [
            ("present\n", NodePresent),
            ("missing-python\n", PythonMissing),
            ("unsupported\n", PlatformUnsupported),
            ("Darwin\nx86_64\n", PlatformUnsupported),
            ("Linux\narm64\n", PlatformUnsupported),
            ("Linux\n\n", SshUnavailable),
            ("Linux\narm64\nextra\n", SshUnavailable),
            ("warning\nDarwin\narm64\n", SshUnavailable),
            ("Darwin\narm64", SshUnavailable),
            ("", SshUnavailable),
        ] {
            assert_eq!(platform(reply.as_bytes()), Err(reason));
        }
        for (code, name) in [
            (NodeMissing, "node_missing"),
            (NodePresent, "node_present"),
            (PythonMissing, "python_missing"),
            (PlatformUnsupported, "platform_unsupported"),
            (BundleInvalid, "bundle_invalid"),
            (SshUnavailable, "ssh_unavailable"),
            (Timeout, "timeout"),
            (CustomPath, "custom_path"),
            (InstallFailed, "install_failed"),
            (InstallUnconfirmed, "install_unconfirmed"),
        ] {
            assert_eq!(serde_json::to_value(code).unwrap(), name);
        }
    }

    #[test]
    fn upload_only_confirms_exact_digest() {
        assert_eq!(confirm_upload(Ok(b"abc\n".to_vec()), "abc"), Ok(()));
        assert_eq!(confirm_upload(Err(Timeout), "abc"), Err(InstallUnconfirmed));
        assert_eq!(
            confirm_upload(Err(SshUnavailable), "abc"),
            Err(InstallFailed)
        );
        for bad in ["", "abc", "xyz\n", "abc\nnoise"] {
            assert_eq!(
                confirm_upload(Ok(bad.as_bytes().to_vec()), "abc"),
                Err(InstallUnconfirmed)
            );
        }
    }

    #[test]
    fn valid_sidecar_binds_platform_digest_and_bytes() {
        let temp = Trial::new("checksum");
        let target = "linux-x64";
        let dir = temp.write(target);
        let (data, hex) = bundle(&temp.0, target).unwrap();
        let body = b"synthetic payload";
        let hash = Sha256::digest(body);
        assert_eq!(hex, format!("{hash:x}"));
        assert_eq!(&data[..10], b"linux-x64\n");
        assert_eq!(&data[10..42], &hash[..]);
        assert_eq!(&data[42..], body);
        fs::write(dir.join("crew-run"), b"changed").unwrap();
        assert_eq!(bundle(&temp.0, target).unwrap_err(), BundleInvalid);
        assert_eq!(bundle(&temp.0, "macos-arm64").unwrap_err(), BundleInvalid);
    }

    #[test]
    fn rejects_missing_non_hex_and_trailing_file_names() {
        let temp = Trial::new("bad");
        let target = "macos-arm64";
        let dir = temp.write(target);
        let path = dir.join("crew-run.sha256");
        for text in [
            "g".repeat(64),
            "1".repeat(63),
            String::new(),
            format!("{:x}  crew-run\n", Sha256::digest(b"synthetic payload")),
        ] {
            fs::write(&path, text).unwrap();
            assert!(bundle(&temp.0, target).is_err());
        }
        fs::remove_file(path).unwrap();
        assert!(bundle(&temp.0, target).is_err());
    }

    #[test]
    fn stalled_and_noisy_children_are_bounded() {
        const MODE: &str = "POCKETCREW_TEST_NODE_IO";
        if let Ok(mode) = env::var(MODE) {
            if mode == "pause" {
                thread::sleep(Duration::from_secs(5));
            } else {
                print!("{}", "x".repeat(300));
            }
            return;
        }
        let child = |mode: &str| {
            let mut c = Command::new(env::current_exe().unwrap());
            c.args([
                "--exact",
                "node::install::tests::stalled_and_noisy_children_are_bounded",
                "--nocapture",
            ])
            .env(MODE, mode);
            c
        };
        assert_eq!(
            exchange(child("pause"), vec![], Duration::from_millis(300)).unwrap_err(),
            Timeout
        );
        assert_eq!(
            exchange(child("noise"), vec![], Duration::from_secs(5)).unwrap_err(),
            SshUnavailable
        );
    }

    #[cfg(any(
        all(target_os = "linux", target_arch = "x86_64"),
        all(target_os = "macos", target_arch = "aarch64")
    ))]
    #[test]
    fn local_helper_rejects_tampering_and_never_replaces_existing_nodes() {
        use std::os::unix::fs::{PermissionsExt, symlink};
        if !Path::new("/usr/bin/python3").is_file() {
            return;
        }
        let temp = Trial::new("publish");
        let run = |command: &str, bytes: Vec<u8>| {
            let mut cmd = Command::new("/bin/sh");
            cmd.env_clear()
                .env("HOME", &temp.0)
                .current_dir(&temp.0)
                .args(["-c", command]);
            exchange(cmd, bytes, Duration::from_secs(10))
        };
        let target = platform(&run(PLATFORM, vec![]).unwrap()).unwrap();
        temp.write(target);
        let (bytes, hash) = bundle(&temp.0, target).unwrap();
        let mut bad = bytes.clone();
        *bad.last_mut().unwrap() ^= 1;
        assert!(run(PUBLISH, bad).is_err());
        let folder = temp.0.join(".pocketcrew");
        assert!(!folder.exists());
        symlink(temp.0.join("nodes"), &folder).unwrap();
        assert!(run(PUBLISH, bytes.clone()).is_err());
        assert!(!temp.0.join("nodes/bin").exists());
        fs::remove_file(&folder).unwrap();
        assert_eq!(
            run(PUBLISH, bytes.clone()).unwrap(),
            format!("{hash}\n").as_bytes()
        );
        let dest = folder.join("bin/crew-run");
        assert_eq!(fs::read(&dest).unwrap(), b"synthetic payload");
        assert_eq!(
            fs::metadata(&dest).unwrap().permissions().mode() & 0o777,
            0o700
        );
        fs::write(&dest, b"existing node").unwrap();
        assert_eq!(run(PLATFORM, vec![]).unwrap(), b"present\n");
        assert!(run(PUBLISH, bytes).is_err());
        assert_eq!(fs::read(dest).unwrap(), b"existing node");
        assert_eq!(fs::read_dir(folder.join("bin")).unwrap().count(), 1);
    }
}
