//! Only operator-owned configuration supplies commands. Never execute strings from a job.
use crate::{candidate, node, resources::valid_alias};
use serde::{Deserialize, Serialize};
use std::{
    env,
    path::Path,
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Check {
    pub host: Option<String>,
    pub os: String,
    pub arch: Option<String>,
    pub command: Vec<String>,
    #[serde(default = "default_timeout")]
    pub timeout: u64,
}
fn default_timeout() -> u64 {
    300
}

#[derive(Serialize, Deserialize, Debug, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Receipt {
    pub commit: String,
    pub os: String,
    pub arch: String,
}
impl Check {
    pub fn validate(&self) -> Result<(), String> {
        if self.host.as_deref().is_some_and(|s| !valid_alias(s))
            || !matches!(self.os.as_str(), "macos" | "linux" | "windows")
            || self.arch.as_deref().is_some_and(|s| !valid_alias(s))
            || self.command.is_empty()
            || self.command.len() > 128
            || self.command[0].trim().is_empty()
            || self
                .command
                .iter()
                .any(|s| s.len() > 4096 || s.chars().any(char::is_control))
            || !(1..=1800).contains(&self.timeout)
        {
            return Err("Invalid device check policy".into());
        }
        Ok(())
    }

    fn accepts(&self, receipt: &Receipt, commit: &str) -> bool {
        self.os == receipt.os
            && self.arch.as_ref().is_none_or(|a| a == &receipt.arch)
            && receipt.commit == commit
    }

    fn local(&self, tree: &Path, commit: &str) -> Result<Receipt, String> {
        self.validate()?;
        let receipt = Receipt {
            commit: commit.into(),
            os: env::consts::OS.into(),
            arch: env::consts::ARCH.into(),
        };
        if !self.accepts(&receipt, commit) {
            return Err("Wrong device platform or architecture".into());
        }
        let mut cmd = Command::new(&self.command[0]);
        cmd.args(&self.command[1..]).current_dir(tree).env_clear();
        for k in [
            "PATH",
            "PATHEXT",
            "HOME",
            "USERPROFILE",
            "LANG",
            "LC_ALL",
            "TMP",
            "TEMP",
            "TMPDIR",
            "SYSTEMROOT",
            "SYSTEMDRIVE",
            "WINDIR",
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "PROGRAMDATA",
            "COMSPEC",
            "LOCALAPPDATA",
            "APPDATA",
            "CARGO_HOME",
            "RUSTUP_HOME",
            "DEVELOPER_DIR",
            "SDKROOT",
        ] {
            if let Some(v) = env::var_os(k) {
                cmd.env(k, v);
            }
        }
        cmd.env("CI", "true")
            .env("CREW_CANDIDATE", commit)
            .env("GIT_TERMINAL_PROMPT", "0")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        let stop = Instant::now() + Duration::from_secs(self.timeout);
        use crate::owned_process::ScopedCommand;
        let (mut child, _scope) = cmd
            .spawn_scoped()
            .map_err(|_| "Cannot start configured device check")?;
        loop {
            match child.try_wait() {
                Ok(Some(status)) if status.success() => return Ok(receipt),
                Ok(Some(status)) => return Err(format!("Device check failed ({status})")),
                Ok(None) if Instant::now() < stop => thread::sleep(Duration::from_millis(40)),
                _ => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err("Device check timed out or stopped. Inspect its processes.".into());
                }
            }
        }
    }
}

pub(crate) fn remote(check: Check, bytes: &[u8], commit: &str) -> Result<Receipt, String> {
    check.validate()?;
    if check.host.is_some() {
        return Err("Nested SSH is not supported".into());
    }
    let mut result = None;
    candidate::unpack_verify(bytes, commit, |tree| {
        result = Some(check.local(tree, commit)?);
        Ok(())
    })?;
    result.ok_or_else(|| "No device receipt".into())
}

pub fn verify(checks: &[Check], tree: &Path, commit: &str) -> Result<String, String> {
    if checks.is_empty() {
        return Err("No device check configured".into());
    }
    let mut passed = Vec::new();
    // Pack before any check runs. Each remote host gets a fresh detached tree.
    let pack = if checks.iter().any(|c| c.host.is_some()) {
        candidate::pack(tree, commit)?
    } else {
        Vec::new()
    };
    for check in checks {
        check.validate()?;
        let name = check.host.as_deref().unwrap_or("local");
        let result = if let Some(host) = &check.host {
            node::verify(host, check, commit, &pack)
        } else {
            check.local(tree, commit)
        };
        let result = result.map_err(|e| format!("{name} · {e}"))?;
        if !check.accepts(&result, commit) {
            return Err("Receipt does not match the requested device and revision".into());
        }
        passed.push(format!("{name} ({} {})", result.os, result.arch));
    }
    Ok(format!("{} · {}", commit, passed.join(", ")))
}
