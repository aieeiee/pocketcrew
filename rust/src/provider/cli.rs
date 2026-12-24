use crate::fleet::{Endpoint, validate_endpoint};
use std::{
    env, fs,
    io::{BufReader, Read, Take, Write},
    path::{Path, PathBuf},
    process::{ChildStdin, ChildStdout, Command, ExitStatus, Stdio},
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc,
    },
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

const LIMIT: u64 = 4 * 1024 * 1024;
const IO_ERROR: &str = "CLI output unavailable";
const TIMEOUT: &str = "CLI timed out; completion unknown";
const PROFILE_ERROR: &str = "Private CLI profile unavailable";
pub(super) type Reader = BufReader<Take<ChildStdout>>;

pub(super) struct Cli<'a> {
    driver: &'a str,
    binary: PathBuf,
    profile: Option<PathBuf>,
    cwd: PathBuf,
    deadline: Instant,
}

pub(crate) fn locate(driver: &str, home: &Path) -> Result<PathBuf, String> {
    let path = env::var_os("PATH").unwrap_or_default();
    let mut dirs: Vec<_> = env::split_paths(&path)
        .filter(|p| p.is_absolute())
        .collect();
    dirs.push(home.join(".local/bin"));
    if driver == "grok" {
        dirs.push(home.join(".grok/bin"));
    }
    #[cfg(unix)]
    dirs.extend(["/opt/homebrew/bin".into(), "/usr/local/bin".into()]);
    #[cfg(windows)]
    if driver == "agy"
        && let Some(dir) = env::var_os("LOCALAPPDATA")
    {
        dirs.push(PathBuf::from(dir).join("agy/bin"));
    }
    for dir in dirs {
        let file = dir.join(format!("{driver}{}", env::consts::EXE_SUFFIX));
        if file.is_file() {
            return Ok(file);
        }
        #[cfg(all(windows, target_arch = "x86_64"))]
        if driver == "codex" && dir.join("codex.cmd").is_file() {
            let vendor = dir.join("node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc");
            for name in ["bin/codex.exe", "codex/codex.exe"] {
                let binary = vendor.join(name);
                if binary.is_file() {
                    return Ok(binary);
                }
            }
        }
    }
    Err(format!("Official {driver} CLI not found"))
}

fn private_dir(path: &Path) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        fs::DirBuilder::new().mode(0o700).create(path)
    }
    #[cfg(not(unix))]
    fs::create_dir(path)
}

fn profile_path(home: &Path, driver: &str, name: &str, create: bool) -> Result<PathBuf, String> {
    let mut path = home.to_owned();
    for part in [".pocketcrew", "profiles", driver, name] {
        path.push(part);
        if create
            && let Err(e) = private_dir(&path)
            && e.kind() != std::io::ErrorKind::AlreadyExists
        {
            return Err(PROFILE_ERROR.into());
        }
        let meta = fs::symlink_metadata(&path).map_err(|_| PROFILE_ERROR)?;
        if !meta.is_dir() || meta.is_symlink() {
            return Err(PROFILE_ERROR.into());
        }
        #[cfg(windows)]
        {
            use std::os::windows::fs::MetadataExt;
            if meta.file_attributes() & 0x400 != 0 {
                return Err(PROFILE_ERROR.into());
            }
        }
    }
    Ok(path)
}

impl<'a> Cli<'a> {
    pub(super) fn new(endpoint: &'a Endpoint, create: bool, timeout: u64) -> Result<Self, String> {
        validate_endpoint(endpoint)?;
        let driver = endpoint.driver.as_str();
        if endpoint.profile.is_some() && matches!(driver, "agy" | "grok") {
            return Err("CLI profile isolation unavailable; use a separate OS login".into());
        }
        let home = env::home_dir()
            .filter(|p| p.is_absolute())
            .ok_or(PROFILE_ERROR)?;
        let binary = locate(driver, &home)?;
        let profile = endpoint
            .profile
            .as_deref()
            .map(|name| profile_path(&home, driver, name, create))
            .transpose()?;
        let unique = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| "Clock unavailable")?
            .as_nanos();
        let id = std::process::id();
        let cwd = env::temp_dir().join(format!("pocketcrew-{id}-{unique}"));
        private_dir(&cwd).map_err(|_| "Cannot create a private CLI workspace")?;
        Ok(Self {
            driver,
            binary,
            profile,
            cwd,
            deadline: Instant::now() + Duration::from_secs(timeout.min(86400)),
        })
    }

    pub(super) fn command(&self) -> Command {
        let mut cmd = Command::new(&self.binary);
        cmd.current_dir(&self.cwd).env_clear();
        for key in [
            "PATH",
            "PATHEXT",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "SYSTEMDRIVE",
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "PROGRAMDATA",
            "LOCALAPPDATA",
            "APPDATA",
            "TEMP",
            "TMP",
            "TMPDIR",
            "HOME",
            "USERPROFILE",
            "USER",
            "USERNAME",
            "LOGNAME",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "TERM",
            "SHELL",
            "DISPLAY",
            "WAYLAND_DISPLAY",
            "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
        ] {
            if let Some(value) = env::var_os(key) {
                cmd.env(key, value);
            }
        }
        cmd.env("NO_COLOR", "1");
        match self.driver {
            "agy" => {
                cmd.env("AGY_CLI_DISABLE_AUTO_UPDATE", "true");
            }
            "claude" => {
                cmd.env("DISABLE_AUTOUPDATER", "1");
            }
            _ => {}
        }
        let key = match self.driver {
            "codex" => "CODEX_HOME",
            "claude" => "CLAUDE_CONFIG_DIR",
            "grok" => "GROK_HOME",
            _ => return cmd,
        };
        if let Some(path) = &self.profile {
            cmd.env(key, path);
            if self.driver == "codex" {
                cmd.args(["-c", "cli_auth_credentials_store=\"file\""]);
            }
        } else if self.driver != "claude"
            && let Some(path) = env::var_os(key).filter(|p| Path::new(p).is_absolute())
        {
            cmd.env(key, path);
        }
        cmd
    }

    pub(super) fn run(&self, args: &[&str], input: String) -> Result<String, String> {
        let (status, text) = self.output(args, input)?;
        if !status.success() {
            return Err(format!("{} CLI command failed", self.driver));
        }
        Ok(text)
    }

    pub(super) fn output(
        &self,
        args: &[&str],
        input: String,
    ) -> Result<(ExitStatus, String), String> {
        self.exchange(args, move |mut stdin, mut stdout| {
            let write = if input.is_empty() {
                drop(stdin);
                None
            } else {
                Some(
                    thread::Builder::new()
                        .spawn(move || stdin.write_all(input.as_bytes()))
                        .map_err(|_| "Cannot start CLI input")?,
                )
            };
            let mut output = String::new();
            stdout.read_to_string(&mut output).map_err(|_| IO_ERROR)?;
            if output.len() as u64 > LIMIT {
                return Err("CLI output too large".into());
            }
            if let Some(write) = write
                && !matches!(write.join(), Ok(Ok(())))
            {
                return Err("CLI input refused".into());
            }
            Ok(output)
        })
    }

    pub(super) fn exchange<T: Send + 'static>(
        &self,
        args: &[&str],
        exchange: impl FnOnce(ChildStdin, Reader) -> Result<T, String> + Send + 'static,
    ) -> Result<(ExitStatus, T), String> {
        execute(self.command().args(args), self.deadline, exchange)
    }
}

impl Drop for Cli<'_> {
    fn drop(&mut self) {
        let _ = fs::remove_dir(&self.cwd);
    }
}

fn execute<T: Send + 'static>(
    cmd: &mut Command,
    deadline: Instant,
    exchange: impl FnOnce(ChildStdin, Reader) -> Result<T, String> + Send + 'static,
) -> Result<(ExitStatus, T), String> {
    static READERS: AtomicUsize = AtomicUsize::new(0);
    struct Permit;
    impl Drop for Permit {
        fn drop(&mut self) {
            READERS.fetch_sub(1, Ordering::Relaxed);
        }
    }
    if Instant::now() >= deadline {
        return Err(TIMEOUT.into());
    }
    READERS
        .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |n| {
            (n < 32).then_some(n + 1)
        })
        .map_err(|_| "Too many pending CLI requests")?;
    let permit = Permit;
    use crate::owned_process::ScopedCommand;
    let (mut child, _scope) = cmd
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn_scoped()
        .map_err(|_| "Cannot start CLI")?;
    let stdin = child.stdin.take().unwrap();
    let stdout = BufReader::new(child.stdout.take().unwrap().take(LIMIT + 1));
    let (tx, rx) = mpsc::sync_channel(1);
    let result = (|| {
        thread::Builder::new()
            .spawn(move || {
                let _guard = permit;
                let _ = tx.send(exchange(stdin, stdout));
            })
            .map_err(|_| IO_ERROR)?;
        let response = rx
            .recv_timeout(deadline.saturating_duration_since(Instant::now()))
            .map_err(|e| match e {
                mpsc::RecvTimeoutError::Timeout => TIMEOUT,
                mpsc::RecvTimeoutError::Disconnected => IO_ERROR,
            })??;
        loop {
            if let Some(status) = child
                .try_wait()
                .map_err(|_| "Cannot read CLI exit status")?
            {
                return Ok((status, response));
            }
            if Instant::now() >= deadline {
                return Err(TIMEOUT.into());
            }
            thread::sleep(Duration::from_millis(15));
        }
    })();
    if result.is_err() {
        if child.kill().is_ok() {
            let _ = child.wait();
        } else {
            let _ = child.try_wait();
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    fn local_runner() -> Cli<'static> {
        let folder = env::temp_dir().join(format!(
            "pocketcrew-provider-test-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        private_dir(&folder).unwrap();
        Cli {
            driver: "codex",
            binary: env::current_exe().unwrap(),
            profile: None,
            cwd: folder,
            deadline: Instant::now() + Duration::from_secs(8),
        }
    }

    fn fake_cli() {
        let mut input = String::new();
        print!("{}", "i".repeat(128 * 1024));
        std::io::stdout().flush().unwrap();
        std::io::stdin().read_to_string(&mut input).unwrap();
        match input.as_str() {
            "block" => thread::sleep(Duration::from_secs(8)),
            "large" => print!("{}", "x".repeat(LIMIT as usize + 1000)),
            _ => {
                assert!(std::env::args().all(|arg| !arg.contains("sample prompt")));
                assert!(std::env::var_os("OPENAI_API_KEY").is_none());
                assert!(std::env::var_os("CODEX_API_KEY").is_none());
                assert!(std::env::var_os("ANTHROPIC_API_KEY").is_none());
                assert!(std::env::var_os("GEMINI_API_KEY").is_none());
                eprintln!("sensitive-stderr");
                print!("response={input}");
            }
        }
    }

    #[test]
    fn subprocess_bounds_output_duration_and_removes_its_empty_directory() {
        if env::current_dir()
            .unwrap()
            .file_name()
            .is_some_and(|s| s.to_string_lossy().starts_with("pocketcrew-provider-test-"))
        {
            return fake_cli();
        }
        let mut runner = local_runner();
        let path = runner.cwd.clone();
        let args = [
            "--exact",
            "provider::cli::tests::subprocess_bounds_output_duration_and_removes_its_empty_directory",
            "--nocapture",
        ];
        let result = runner.run(&args, "sample prompt".repeat(10240)).unwrap();
        assert!(result.contains("response=sample prompt"));
        assert!(!result.contains("sensitive-stderr"));
        assert_eq!(
            runner.run(&args, "large".into()).unwrap_err(),
            "CLI output too large"
        );
        runner.deadline = Instant::now() + Duration::from_millis(300);
        assert_eq!(runner.run(&args, "block".into()).unwrap_err(), TIMEOUT);
        drop(runner);
        assert!(!path.exists());
    }

    #[test]
    fn private_profiles_never_fall_back_to_shared_configuration() {
        let mut runner = local_runner();
        let home = runner.cwd.clone();
        assert!(profile_path(&home, "codex", "example", false).is_err());
        let named = profile_path(&home, "codex", "example", true).unwrap();
        assert_eq!(named, home.join(".pocketcrew/profiles/codex/example"));
        runner.profile = Some(named.clone());
        let cmd = runner.command();
        let value = cmd
            .get_envs()
            .find(|(key, _)| *key == "CODEX_HOME")
            .unwrap()
            .1
            .unwrap();
        assert_eq!(value, named);
        assert_ne!(cmd.get_current_dir().unwrap(), named);
        for path in named.ancestors().take_while(|path| *path != home) {
            fs::remove_dir(path).unwrap();
        }
    }
}
