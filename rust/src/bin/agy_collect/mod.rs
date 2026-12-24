use std::{
    io::Read,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc,
    },
    thread,
    time::{Duration, Instant},
};

pub const USAGE: &str =
    "crew-agy --db ABS --account alias [--ssh host-alias] [--agy ABS] [--watch seconds>=60]";
const LIMIT: u64 = 1024 * 1024;

#[derive(Debug)]
pub struct Options {
    pub db: PathBuf,
    pub account: String,
    pub watch: Option<Duration>,
    host: Option<String>,
    agy: String,
}

impl Options {
    pub fn parse(args: Vec<String>) -> Result<Self, &'static str> {
        let mut args = args.into_iter();
        let (mut db, mut account, mut host, mut agy, mut watch) = (None, None, None, None, None);
        while let Some(flag) = args.next() {
            let value = args.next().ok_or(USAGE)?;
            match flag.as_str() {
                "--db" if db.is_none() && Path::new(&value).is_absolute() => {
                    db = Some(PathBuf::from(value))
                }
                "--account"
                    if account.is_none() && pocketcrew_core::resources::valid_alias(&value) =>
                {
                    account = Some(value)
                }
                "--ssh"
                    if host.is_none()
                        && value.starts_with(|c: char| c.is_ascii_alphanumeric())
                        && value.bytes().all(safe) =>
                {
                    host = Some(value)
                }
                "--agy" if agy.is_none() => agy = Some(value),
                "--watch" if watch.is_none() => {
                    let seconds = value.parse::<u32>().map_err(|_| USAGE)?;
                    if seconds < 60 {
                        return Err(USAGE);
                    }
                    watch = Some(Duration::from_secs(seconds.into()));
                }
                _ => return Err(USAGE),
            }
        }
        let agy = agy.unwrap_or_else(|| "agy".into());
        if agy != "agy" {
            // OpenSSH joins remote arguments for the login shell. Only literal path bytes are safe.
            let valid = if host.is_some() {
                agy.starts_with('/') && agy.bytes().all(|b| b == b'/' || safe(b))
            } else {
                Path::new(&agy).is_absolute()
            };
            if !valid {
                return Err(USAGE);
            }
        }
        Ok(Self {
            db: db.ok_or(USAGE)?,
            account: account.ok_or(USAGE)?,
            watch,
            host,
            agy,
        })
    }

    fn command(&self) -> Command {
        if let Some(host) = &self.host {
            let mut ssh = Command::new("ssh");
            ssh.args([
                "-T",
                "-oBatchMode=yes",
                "-oStrictHostKeyChecking=yes",
                "-oUpdateHostKeys=no",
                "-oClearAllForwardings=yes",
                "-oForwardAgent=no",
                "-oConnectTimeout=10",
                host,
                &self.agy,
            ]);
            ssh
        } else {
            Command::new(&self.agy)
        }
    }

    pub fn collect(&self) -> Result<(String, String), String> {
        let run = |args: &[&str]| {
            capture(self.command().args(args), Duration::from_secs(30))
                .map_err(|reason| format!("agy {}: {reason}", args[0]))
        };
        Ok((run(&["models"])?, run(&["usage", "--json"])?))
    }
}

fn safe(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b"._-".contains(&b)
}

fn capture(cmd: &mut Command, timeout: Duration) -> Result<String, &'static str> {
    // A grandchild may retain a pipe even after a timeout. Bound readers across watch cycles.
    static READERS: AtomicUsize = AtomicUsize::new(0);
    struct Permit;
    impl Drop for Permit {
        fn drop(&mut self) {
            READERS.fetch_sub(1, Ordering::Relaxed);
        }
    }
    READERS
        .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |n| {
            (n < 4).then_some(n + 1)
        })
        .map_err(|_| "previous commands still hold output pipes")?;
    let permit = Permit;
    use pocketcrew_core::owned_process::ScopedCommand;
    let (mut child, _scope) = cmd
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .stdout(Stdio::piped())
        .spawn_scoped()
        .map_err(|_| "launch failed")?;
    let start = Instant::now();
    let stdout = child.stdout.take().unwrap();
    let (send, recv) = mpsc::channel();
    // Drain while the process runs. A descendant holding the pipe must not block the caller.
    thread::spawn(move || {
        let mut bytes = Vec::new();
        let result = stdout
            .take(LIMIT + 1)
            .read_to_end(&mut bytes)
            .map(|_| bytes);
        drop(permit);
        let _ = send.send(result);
    });
    let result = (|| {
        let bytes = recv
            .recv_timeout(timeout)
            .map_err(|_| "timeout")?
            .map_err(|_| "read failed")?;
        if bytes.len() as u64 > LIMIT {
            return Err("output too large");
        }
        loop {
            if let Some(status) = child.try_wait().map_err(|_| "wait failed")? {
                if !status.success() {
                    return Err("command failed");
                }
                return String::from_utf8(bytes).map_err(|_| "invalid UTF-8");
            }
            if start.elapsed() >= timeout {
                return Err("timeout");
            }
            thread::sleep(Duration::from_millis(20));
        }
    })();
    if result.is_err() {
        let _ = child.kill();
        let _ = child.wait();
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    fn parse(extra: &[&str]) -> Result<Options, &'static str> {
        let mut args = vec![
            "--db".into(),
            std::env::current_exe().unwrap().display().to_string(),
            "--account".into(),
            "seat".into(),
        ];
        args.extend(extra.iter().map(|s| s.to_string()));
        Options::parse(args)
    }

    #[test]
    fn capture_bounds() {
        match std::env::var("POCKETCREW_CAPTURE_TEST").as_deref() {
            Ok("sleep") => return thread::sleep(Duration::from_secs(5)),
            Ok("large") => return print!("{}", "x".repeat(LIMIT as usize + 1)),
            _ => {}
        }
        let mut cmd = Command::new(std::env::current_exe().unwrap());
        cmd.args(["capture_bounds", "--nocapture"]);
        cmd.env("POCKETCREW_CAPTURE_TEST", "sleep");
        assert_eq!(
            capture(&mut cmd, Duration::from_millis(100)),
            Err("timeout")
        );
        cmd.env("POCKETCREW_CAPTURE_TEST", "large");
        assert_eq!(
            capture(&mut cmd, Duration::from_secs(5)),
            Err("output too large")
        );
    }
    #[test]
    fn local_once() {
        let opts = parse(&[]).unwrap();
        assert!(opts.watch.is_none());
        assert_eq!(opts.command().get_program(), "agy");
        assert!(parse(&["--agy", "relative"]).is_err());
    }

    #[test]
    fn strict_ssh() {
        let cmd = parse(&["--ssh", "mac-1", "--agy", "/opt/bin/agy"])
            .unwrap()
            .command();
        assert_eq!(cmd.get_program(), "ssh");
        let mut args = cmd.get_args().collect::<Vec<_>>().into_iter();
        assert_eq!(args.next_back().unwrap(), "/opt/bin/agy");
        assert_eq!(args.next_back().unwrap(), "mac-1");
        assert!(args.clone().any(|a| a == "-oBatchMode=yes"));
        assert!(args.any(|a| a == "-oStrictHostKeyChecking=yes"));
    }

    #[test]
    fn no_remote_shell_syntax() {
        for host in ["-V", "a b", "x@y", "a;id", "a\nb"] {
            assert!(parse(&["--ssh", host]).is_err());
        }
        for path in ["/a;id", "/a b", "/a$(id)", "~/agy", "-v"] {
            assert!(parse(&["--agy", path, "--ssh", "mac"]).is_err());
        }
    }

    #[test]
    fn watch_and_duplicates() {
        assert_eq!(
            parse(&["--watch", "60"]).unwrap().watch,
            Some(Duration::from_secs(60))
        );
        assert!(parse(&["--watch", "59"]).is_err());
        assert!(
            Options::parse(vec![
                "--account".into(),
                "bad alias".into(),
                "--db".into(),
                std::env::current_exe().unwrap().display().to_string()
            ])
            .is_err()
        );
        assert!(parse(&["--account", "two"]).is_err());
        assert!(parse(&["--extra", "x"]).is_err());
    }

    #[test]
    fn capture_local_test_runner() {
        let mut cmd = Command::new(std::env::current_exe().unwrap());
        let result = capture(cmd.arg("--list"), Duration::from_secs(5)).unwrap();
        assert!(result.contains("capture_local_test_runner"));
        assert_eq!(
            capture(cmd.arg("--invalid-option"), Duration::from_secs(5)),
            Err("command failed")
        );
    }
}
