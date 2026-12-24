//! Local observations only. Process IDs never imply ownership of a session.
//! Never open a rollout, transcript, conversation database, or process command line.
use serde::{Deserialize, Serialize};
use std::{
    env, fs,
    io::Read,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant, UNIX_EPOCH},
};

#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct Session {
    pub driver: String,
    pub id: String,
    pub profile: Option<String>,
    pub state: String,
    pub source: String,
    pub at: Option<u64>,
}

const PER_DRIVER: usize = 24;
const MAX_OUTPUT: usize = 512 * 1024;
const TIMEOUT: Duration = Duration::from_secs(4);

fn uuid(id: &str) -> Option<String> {
    (id.len() == 36
        && id.bytes().enumerate().all(|(i, b)| match i {
            8 | 13 | 18 | 23 => b == b'-',
            _ => b.is_ascii_hexdigit(),
        }))
    .then(|| id.to_ascii_lowercase())
}

fn timestamp(meta: &fs::Metadata) -> Option<u64> {
    Some(
        meta.modified()
            .ok()?
            .duration_since(UNIX_EPOCH)
            .ok()?
            .as_secs(),
    )
}

fn plain(path: &Path) -> Option<fs::Metadata> {
    let meta = path.symlink_metadata().ok()?;
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return None;
        }
    }
    (!meta.is_symlink()).then_some(meta)
}

fn entries(path: &Path, limit: usize) -> impl Iterator<Item = PathBuf> {
    plain(path)
        .filter(fs::Metadata::is_dir)
        .and_then(|_| path.read_dir().ok())
        .into_iter()
        .flatten()
        .take(limit)
        .filter_map(Result::ok)
        .map(|entry| entry.path())
}

fn file_id(driver: &str, path: &Path) -> Option<String> {
    let name = path.file_name()?.to_str()?;
    match driver {
        "claude" => uuid(name.strip_suffix(".jsonl")?),
        "codex" => {
            let rest = name.strip_prefix("rollout-")?.strip_suffix(".jsonl")?;
            let (date, id) = rest.split_at_checked(20)?;
            if !date.bytes().enumerate().all(|(i, b)| match i {
                4 | 7 | 13 | 16 | 19 => b == b'-',
                10 => b == b'T',
                _ => b.is_ascii_digit(),
            }) {
                return None;
            }
            uuid(id)
        }
        "agy" => uuid(
            name.strip_suffix(".pb")
                .or_else(|| name.strip_suffix(".db"))?,
        ),
        _ => None,
    }
}

fn files(
    root: &Path,
    driver: &str,
    profile: Option<&str>,
    budget: &mut usize,
    out: &mut Vec<Session>,
) {
    let (subdir, depth) = match driver {
        "codex" => ("sessions", 3),
        "claude" => ("projects", 1),
        "agy" => ("conversations", 0),
        _ => return,
    };
    if plain(root).is_none_or(|m| !m.is_dir()) {
        return;
    }
    let mut dirs = vec![root.join(subdir)];
    for level in 0..depth {
        let mut next = Vec::new();
        for dir in dirs {
            for path in entries(&dir, (*budget).min(512)) {
                *budget -= 1;
                if driver == "codex"
                    && !path.file_name().and_then(|s| s.to_str()).is_some_and(|s| {
                        s.len() == if level == 0 { 4 } else { 2 }
                            && s.bytes().all(|b| b.is_ascii_digit())
                    })
                {
                    continue;
                }
                if let Some(meta) = plain(&path).filter(fs::Metadata::is_dir) {
                    next.push((timestamp(&meta), path));
                }
            }
        }
        next.sort_unstable_by(|a, b| b.cmp(a));
        dirs = next
            .into_iter()
            .take(if driver == "codex" { 4 } else { 32 })
            .map(|(_, p)| p)
            .collect();
    }
    for dir in dirs {
        for file in entries(&dir, (*budget).min(1024)) {
            *budget -= 1;
            let Some(id) = file_id(driver, &file) else {
                continue;
            };
            let Some(meta) = plain(&file).filter(fs::Metadata::is_file) else {
                continue;
            };
            out.push(Session {
                driver: driver.into(),
                id,
                profile: profile.map(str::to_owned),
                state: "history".into(),
                source: "history_file".into(),
                at: timestamp(&meta),
            });
        }
    }
}

fn history(home: &Path) -> Vec<Session> {
    let mut rows = Vec::new();
    for (driver, root) in [("codex", ".codex"), ("claude", ".claude")] {
        files(&home.join(root), driver, None, &mut 2048, &mut rows);
    }
    let gemini = home.join(".gemini");
    if plain(&gemini).is_some_and(|m| m.is_dir()) {
        files(
            &gemini.join("antigravity-cli"),
            "agy",
            None,
            &mut 1024,
            &mut rows,
        );
    }
    let pocket = home.join(".pocketcrew");
    if plain(&pocket).is_some_and(|m| m.is_dir())
        && plain(&pocket.join("profiles")).is_some_and(|m| m.is_dir())
    {
        for driver in ["codex", "claude"] {
            let mut total = 2048;
            for path in entries(&pocket.join("profiles").join(driver), 16) {
                let Some(alias) = path
                    .file_name()
                    .and_then(|s| s.to_str())
                    .filter(|s| crate::resources::valid_alias(s))
                else {
                    continue;
                };
                let mut remaining = total.min(512);
                total -= remaining;
                files(&path, driver, Some(alias), &mut remaining, &mut rows);
                total += remaining;
            }
        }
    }
    rows
}

// Bound both the read and the wait, including when a provider leaves a pipe open.
fn capture(cmd: Command) -> Option<Vec<u8>> {
    capture_with_timeout(cmd, TIMEOUT)
}
pub fn capture_with_timeout(mut cmd: Command, timeout: Duration) -> Option<Vec<u8>> {
    use crate::owned_process::ScopedCommand;
    let stop = Instant::now() + timeout;
    let (mut child, scope) = cmd
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .stdout(Stdio::piped())
        .spawn_scoped()
        .ok()?;
    let pipe = child.stdout.take()?;
    let (send, recv) = mpsc::sync_channel(1);
    thread::spawn(move || {
        let mut data = Vec::new();
        if pipe
            .take(MAX_OUTPUT as u64 + 1)
            .read_to_end(&mut data)
            .is_ok()
            && data.len() <= MAX_OUTPUT
        {
            let _ = send.send(data);
        }
    });
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => {
                return recv
                    .recv_timeout(stop.saturating_duration_since(Instant::now()))
                    .ok();
            }
            Ok(Some(_)) => return None,
            Ok(None) if Instant::now() < stop => thread::sleep(Duration::from_millis(25)),
            _ => {
                drop(scope);
                #[cfg(not(windows))]
                {
                    let _ = child.kill();
                    let _ = child.wait();
                }
                return None;
            }
        }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Active {
    session_id: Option<String>,
    started_at: Option<u64>,
    status: Option<serde_json::Value>,
    state: Option<serde_json::Value>,
}

fn agent_state(row: &Active) -> &'static str {
    match row
        .status
        .as_ref()
        .or(row.state.as_ref())
        .and_then(serde_json::Value::as_str)
    {
        Some("blocked") => "blocked",
        Some("waiting_approval" | "permission_required" | "needs_permission") => "waiting_approval",
        Some("waiting_input" | "needs_input") => "waiting_input",
        Some("idle") => "idle",
        Some("working") => "working",
        _ => "live",
    }
}

fn listed(driver: &str, data: &[u8]) -> Vec<Session> {
    if driver == "claude" {
        return serde_json::from_slice::<Vec<Active>>(data)
            .unwrap_or_default()
            .into_iter()
            .filter_map(|row| {
                Some(Session {
                    driver: driver.into(),
                    id: uuid(row.session_id.as_deref()?)?,
                    profile: None,
                    state: agent_state(&row).into(),
                    source: "claude_agents".into(),
                    at: row.started_at.map(|ms| ms / 1000),
                })
            })
            .take(PER_DRIVER)
            .collect();
    }
    let source = match driver {
        "agy" => "agy_list",
        "grok" => "grok_list",
        _ => return vec![],
    };
    data.split(|&b| b == b'\n')
        .filter_map(|line| {
            let id = line.split(|b| b.is_ascii_whitespace()).next()?;
            Some(Session {
                driver: driver.into(),
                id: uuid(std::str::from_utf8(id).ok()?)?,
                profile: None,
                state: "history".into(),
                source: source.into(),
                at: None,
            })
        })
        .take(PER_DRIVER)
        .collect()
}

fn provider(home: &Path, driver: &str) -> Vec<Session> {
    let args: &[&str] = match driver {
        "claude" => &["agents", "--json"],
        "agy" => &["conversations", "list", "--sort", "age", "--limit", "24"],
        "grok" => &["sessions", "list", "--all", "--limit", "24"],
        _ => return vec![],
    };
    let mut locations = vec![home.join(".local/bin"), home.join(".grok/bin")];
    #[cfg(windows)]
    if let Some(dir) = env::var_os("LOCALAPPDATA") {
        locations.push(PathBuf::from(dir).join("agy/bin"));
    }
    #[cfg(unix)]
    locations.extend([
        PathBuf::from("/usr/local/bin"),
        PathBuf::from("/opt/homebrew/bin"),
    ]);
    locations.extend(env::split_paths(&env::var_os("PATH").unwrap_or_default()).take(96));
    let name = format!("{driver}{}", env::consts::EXE_SUFFIX);
    let Some(bin) = locations
        .into_iter()
        .filter(|p| p.is_absolute())
        .map(|p| p.join(&name))
        .find(|p| p.is_file())
    else {
        return vec![];
    };
    let mut cmd = Command::new(bin);
    cmd.current_dir(home).env_clear();
    for key in [
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "USERPROFILE",
        "SYSTEMROOT",
        "LOCALAPPDATA",
        "APPDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "WINDIR",
    ] {
        if let Some(val) = env::var_os(key) {
            cmd.env(key, val);
        }
    }
    cmd.args(args)
        .env("AGY_CLI_DISABLE_AUTO_UPDATE", "true")
        .env("DISABLE_AUTOUPDATER", "1")
        .env("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        .env("NO_COLOR", "1");
    capture(cmd)
        .map(|data| listed(driver, &data))
        .unwrap_or_default()
}

fn process_driver(name: &str) -> Option<&'static str> {
    let name = name.strip_suffix(".exe").unwrap_or(name);
    ["codex", "claude", "agy", "grok"]
        .into_iter()
        .find(|driver| *driver == name)
}

fn process_row(pid: u32, driver: &str) -> Session {
    Session {
        driver: driver.into(),
        id: format!("pid:{pid}"),
        profile: None,
        state: "process".into(),
        source: "process".into(),
        at: None,
    }
}

#[cfg(any(not(windows), test))]
fn process_rows(data: &[u8]) -> Vec<Session> {
    data.split(|&b| b == b'\n')
        .filter_map(|line| {
            let mut fields = std::str::from_utf8(line).ok()?.split_whitespace();
            let pid = fields.next()?.parse::<u32>().ok()?;
            let driver = process_driver(&fields.next()?.to_ascii_lowercase())?;
            (pid != 0 && fields.next().is_none()).then(|| process_row(pid, driver))
        })
        .take(64)
        .collect()
}

#[cfg(windows)]
mod windows;

#[cfg(windows)]
use windows::process_sample;

#[cfg(not(windows))]
fn process_sample() -> Vec<Session> {
    let mut cmd = Command::new("/bin/ps");
    cmd.env_clear().args([
        "x",
        "-o",
        if cfg!(target_os = "macos") {
            "pid=,ucomm="
        } else {
            "pid=,comm="
        },
    ]);
    capture(cmd)
        .map(|data| process_rows(&data))
        .unwrap_or_default()
}

fn combine(mut rows: Vec<Session>) -> Vec<Session> {
    rows.sort_by_key(|r| {
        (
            match r.state.as_str() {
                "live" | "blocked" | "waiting_approval" | "waiting_input" | "idle" | "working" => 0,
                "history" => 1,
                _ => 2,
            },
            std::cmp::Reverse(r.at),
        )
    });
    let mut unique = std::collections::BTreeSet::new();
    let mut counts = std::collections::BTreeMap::new();
    rows.retain(|row| {
        let n = counts
            .entry((row.driver.clone(), row.state == "process"))
            .or_insert(0);
        if *n >= PER_DRIVER
            || !unique.insert((row.driver.clone(), row.profile.clone(), row.id.clone()))
        {
            return false;
        }
        *n += 1;
        true
    });
    rows
}

pub fn sessions() -> Vec<Session> {
    let Some(home) = env::home_dir().filter(|p| p.is_absolute()) else {
        return vec![];
    };
    thread::scope(|scope| {
        let base = &home;
        let processes = scope.spawn(process_sample);
        let mut rows = history(&home);
        // Finish the process sample before starting our own provider probes.
        rows.extend(processes.join().unwrap_or_default());
        let providers =
            ["claude", "agy", "grok"].map(|driver| scope.spawn(move || provider(base, driver)));
        for provider in providers {
            rows.extend(provider.join().unwrap_or_default());
        }
        combine(rows)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    const ID: &str = "12345678-abcd-4000-8000-0123456789ab";
    #[test]
    fn strict_filenames() {
        let codex = format!("rollout-2026-10-15T12-00-59-{ID}.jsonl");
        assert_eq!(file_id("codex", Path::new(&codex)).as_deref(), Some(ID));
        assert_eq!(
            file_id("claude", Path::new(&format!("{ID}.jsonl"))).as_deref(),
            Some(ID)
        );
        assert!(file_id("claude", Path::new(&codex)).is_none());
        assert!(file_id("agy", Path::new(&format!("{ID}.db-wal"))).is_none());
        assert!(file_id("codex", Path::new(&format!("rollout-private-{ID}.jsonl"))).is_none());
        assert!(uuid("12345678-abcd-4000-8000-0123456789ag").is_none());
    }
    #[test]
    fn active_metadata_only() {
        let input = serde_json::json!([{"sessionId":ID,"startedAt":1700000000123u64,"name":"private","cwd":"secret"},{"sessionId":"untrusted"}]);
        let rows = listed("claude", input.to_string().as_bytes());
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].at, Some(1700000000));
        assert_eq!(rows[0].state, "live");
        let data = serde_json::to_string(&rows).unwrap();
        assert!(!data.contains("private") && !data.contains("secret"));
        assert!(listed("claude", br#"{"sessionId":"""#).is_empty());
    }
    #[test]
    fn opaque_agent_status_is_not_a_blocker() {
        for (status, expected) in [
            ("blocked", "blocked"),
            ("permission_required", "waiting_approval"),
            ("idle", "idle"),
            ("waiting", "live"),
            ("private", "live"),
        ] {
            let raw = serde_json::json!([{"sessionId":ID,"status":status}]);
            let rows = listed("claude", raw.to_string().as_bytes());
            assert_eq!(rows[0].state, expected);
            assert!(!serde_json::to_string(&rows).unwrap().contains("private"));
        }
    }
    #[test]
    fn listings_do_not_expose_descriptions() {
        for driver in ["agy", "grok"] {
            let rows = listed(
                driver,
                format!("title {ID}\n{ID}   secret\nfoo\n").as_bytes(),
            );
            assert_eq!(rows.len(), 1);
            assert_eq!(rows[0].state, "history");
            assert_eq!(rows[0].id, ID);
            assert!(!serde_json::to_string(&rows).unwrap().contains("secret"));
        }
    }
    #[test]
    fn process_is_never_a_live_session() {
        let rows = process_rows(b" 12 codex\n35 Claude.exe\r\n20 node\n0 agy\n91 grok args\n");
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].id, "pid:12");
        assert!(
            rows.iter()
                .all(|r| r.state == "process" && r.at.is_none() && r.profile.is_none())
        );
    }
    #[test]
    fn bounded_and_profile_aware() {
        let mut rows = listed(
            "claude",
            serde_json::json!([{"sessionId":ID}]).to_string().as_bytes(),
        );
        let mut copy = rows[0].clone();
        copy.state = "history".into();
        rows.push(copy.clone());
        copy.profile = Some("second".into());
        rows.push(copy);
        rows.extend(process_rows(
            (1..100)
                .map(|n| format!("{n} claude\n"))
                .collect::<String>()
                .as_bytes(),
        ));
        let rows = combine(rows);
        assert_eq!(rows.len(), PER_DRIVER + 2);
        assert_eq!(rows[0].state, "live");
        assert_eq!(rows[1].profile.as_deref(), Some("second"));
    }
}
