//! One request over an authenticated SSH stdin. No listener or shell-supplied task text.
mod install;
use crate::{
    fleet::{Endpoint, Observation, validate_endpoint},
    provider,
    resources::valid_alias,
};
pub use install::{Diagnosis, diagnose, install, install_diagnosed};
use serde::{Deserialize, Serialize};
use std::{
    env,
    io::{self, Read, Write},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

#[derive(Serialize, Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case", deny_unknown_fields)]
pub enum Message {
    Inventory,
    Probe {
        endpoint: Endpoint,
    },
    Verify {
        check: crate::gate::Check,
        commit: String,
    },
    Ask {
        endpoint: Endpoint,
        model: String,
        prompt: String,
        timeout: u64,
        identity: String,
        reserve_percent: u8,
        #[serde(default)]
        device: Option<String>,
    },
}
const VERSION: &str = "pocketcrew-node/2";
const MAX_HEADER: usize = 6 * 1024 * 1024;
const MAX_BODY: usize = 96 * 1024 * 1024;
const BAD: &str = "Invalid node protocol";
const FAILED: &str = "SSH node unavailable. Check host, key and installed crew-run.";
const TIMEOUT: &str = "Node timed out. Check remote completion before retrying.";

#[derive(Serialize, Deserialize)]
struct Reply {
    version: String,
    result: Result<serde_json::Value, String>,
}

fn ssh(host: &str, tty: bool) -> Result<Command, String> {
    if !valid_alias(host) {
        return Err("Invalid SSH alias".into());
    }
    let bin = env::var("CREW_REMOTE_BIN").unwrap_or_else(|_| ".pocketcrew/bin/crew-run".into());
    if bin.is_empty()
        || bin.len() > 512
        || bin.starts_with('-')
        || bin.contains("..")
        || !bin
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-_/.".contains(&b))
    {
        return Err("Invalid remote binary path".into());
    }
    let mut c = ssh_base(host, tty)?;
    c.arg(bin);
    Ok(c)
}
pub(super) fn ssh_base(host: &str, tty: bool) -> Result<Command, String> {
    if !valid_alias(host) {
        return Err("Invalid SSH alias".into());
    }
    let mut c = Command::new("ssh");
    c.args([
        if tty { "-tt" } else { "-T" },
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ServerAliveInterval=10",
        "-o",
        "ServerAliveCountMax=2",
        "--",
        host,
    ]);
    Ok(c)
}

pub fn dedicated_agy(ep: &Endpoint, logout: bool) -> Result<(), String> {
    validate_endpoint(ep)?;
    if ep.driver != "agy" || ep.profile.is_some() {
        return Err("Only a dedicated remote AGY login is supported".into());
    }
    let host = ep
        .host
        .as_deref()
        .ok_or("Specify a dedicated AGY SSH login")?;
    let status = ssh(host, true)?
        .args([
            "node-dedicated-agy",
            if logout { "logout" } else { "login" },
        ])
        .status()
        .map_err(|_| FAILED)?;
    if !status.success() {
        return Err("Dedicated AGY login command failed".into());
    }
    Ok(())
}

pub fn auth(ep: &Endpoint, logout: bool) -> Result<(), String> {
    validate_endpoint(ep)?;
    let Some(host) = ep.host.as_ref() else {
        return provider::auth(ep, logout);
    };
    let profile = ep
        .profile
        .as_deref()
        .ok_or("Use the official CLI directly for a shared profile")?;
    let status = ssh(host, true)?
        .args([
            "node-auth",
            &ep.driver,
            profile,
            if logout { "logout" } else { "login" },
        ])
        .status()
        .map_err(|_| FAILED)?;
    if !status.success() {
        return Err("Remote CLI login command failed".into());
    }
    Ok(())
}

fn remote(
    host: &str,
    message: &Message,
    body: &[u8],
    timeout: u64,
) -> Result<serde_json::Value, String> {
    let head = serde_json::to_vec(&(VERSION, message)).map_err(|_| BAD)?;
    if head.len() > MAX_HEADER || body.len() > MAX_BODY {
        return Err("Node request too large".into());
    }
    let mut child = ssh(host, false)?
        .arg("node")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| FAILED)?;
    let mut input = child.stdin.take().ok_or(FAILED)?;
    let output = child.stdout.take().ok_or(FAILED)?;
    let stop = Instant::now() + Duration::from_secs(timeout + 18);
    let payload = body.to_owned();
    let (send, recv) = mpsc::sync_channel(1);
    thread::spawn(move || {
        let res = input
            .write_all(&(head.len() as u32).to_be_bytes())
            .and_then(|_| input.write_all(&head))
            .and_then(|_| input.write_all(&payload));
        drop(input);
        let mut raw = Vec::new();
        if res.is_ok()
            && output
                .take((MAX_HEADER + 1) as u64)
                .read_to_end(&mut raw)
                .is_ok()
            && raw.len() <= MAX_HEADER
        {
            let _ = send.send(raw);
        }
    });
    let raw = match recv.recv_timeout(stop.saturating_duration_since(Instant::now())) {
        Ok(b) => b,
        Err(e) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(if e == mpsc::RecvTimeoutError::Timeout {
                TIMEOUT
            } else {
                FAILED
            }
            .into());
        }
    };
    loop {
        if let Some(status) = child.try_wait().map_err(|_| FAILED)? {
            if !status.success() {
                return Err(FAILED.into());
            }
            break;
        }
        if Instant::now() >= stop {
            let _ = child.kill();
            let _ = child.wait();
            return Err(TIMEOUT.into());
        }
        thread::sleep(Duration::from_millis(25));
    }
    let response: Reply = serde_json::from_slice(&raw).map_err(|_| FAILED)?;
    if response.version != VERSION {
        return Err(BAD.into());
    }
    response.result
}

pub fn inventory(host: Option<&str>) -> Result<crate::devices::Inventory, String> {
    match host {
        None => crate::devices::inspect(),
        Some(h) => {
            serde_json::from_value(remote(h, &Message::Inventory, &[], 75)?).map_err(|_| BAD.into())
        }
    }
}
pub fn probe(ep: &Endpoint) -> Result<Observation, String> {
    validate_endpoint(ep)?;
    let Some(host) = ep.host.as_ref() else {
        return provider::probe(ep);
    };
    let mut endpoint = ep.clone();
    endpoint.host = None;
    serde_json::from_value(remote(host, &Message::Probe { endpoint }, &[], 40)?)
        .map_err(|_| BAD.into())
}

pub fn ask(
    ep: &Endpoint,
    model: &str,
    prompt: &str,
    timeout: u64,
    identity: &str,
    reserve_percent: u8,
    device: Option<&str>,
) -> Result<String, String> {
    validate_endpoint(ep)?;
    let Some(host) = ep.host.as_ref() else {
        crate::devices::verify(device)?;
        return provider::ask(ep, model, prompt, timeout, identity, reserve_percent);
    };
    let mut endpoint = ep.clone();
    endpoint.host = None;
    let msg = Message::Ask {
        endpoint,
        model: model.into(),
        prompt: prompt.into(),
        timeout,
        identity: identity.into(),
        reserve_percent,
        device: device.map(str::to_owned),
    };
    remote(host, &msg, &[], timeout)?
        .as_str()
        .map(str::to_owned)
        .ok_or_else(|| BAD.into())
}

pub fn verify(
    host: &str,
    check: &crate::gate::Check,
    commit: &str,
    body: &[u8],
) -> Result<crate::gate::Receipt, String> {
    let mut local = check.clone();
    local.host = None;
    let msg = Message::Verify {
        check: local,
        commit: commit.into(),
    };
    serde_json::from_value(remote(host, &msg, body, check.timeout + 90)?).map_err(|_| BAD.into())
}

fn receive() -> Result<serde_json::Value, String> {
    let mut input = io::stdin().lock();
    let mut size = [0u8; 4];
    input.read_exact(&mut size).map_err(|_| BAD)?;
    let len = u32::from_be_bytes(size) as usize;
    if !(1..=MAX_HEADER).contains(&len) {
        return Err(BAD.into());
    }
    let mut head = vec![0; len];
    input.read_exact(&mut head).map_err(|_| BAD)?;
    let (version, msg): (String, Message) = serde_json::from_slice(&head).map_err(|_| BAD)?;
    if version != VERSION {
        return Err(BAD.into());
    }
    let mut body = Vec::new();
    input
        .take((MAX_BODY + 1) as u64)
        .read_to_end(&mut body)
        .map_err(|_| BAD)?;
    if body.len() > MAX_BODY {
        return Err(BAD.into());
    }
    match msg {
        Message::Inventory if body.is_empty() => {
            serde_json::to_value(crate::devices::inspect()?).map_err(|_| BAD.into())
        }
        Message::Verify { check, commit } if !body.is_empty() => {
            serde_json::to_value(crate::gate::remote(check, &body, &commit)?)
                .map_err(|_| BAD.into())
        }
        Message::Probe { endpoint } if endpoint.host.is_none() && body.is_empty() => {
            validate_endpoint(&endpoint)?;
            serde_json::to_value(provider::probe(&endpoint)?).map_err(|_| BAD.into())
        }
        Message::Ask {
            endpoint,
            model,
            prompt,
            timeout,
            identity,
            reserve_percent,
            device,
        } if endpoint.host.is_none() && body.is_empty() && (5..=1800).contains(&timeout) => {
            validate_endpoint(&endpoint)?;
            crate::devices::verify(device.as_deref())?;
            Ok(serde_json::Value::String(provider::ask(
                &endpoint,
                &model,
                &prompt,
                timeout,
                &identity,
                reserve_percent,
            )?))
        }
        _ => Err(BAD.into()),
    }
}
pub fn serve() -> Result<(), String> {
    let result = receive();
    serde_json::to_writer(
        io::stdout().lock(),
        &Reply {
            version: VERSION.into(),
            result,
        },
    )
    .map_err(|_| BAD.into())
}
