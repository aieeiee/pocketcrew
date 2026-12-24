#[path = "crew_project/situation.rs"]
mod situation;

use pocketcrew_core::{
    control,
    journal::Journal,
    monitor,
    protocol::{self, Protocol},
    session_inventory::capture_with_timeout,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    io::{self, Read},
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Projects {
    roots: Vec<Project>,
    registry: Option<PathBuf>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Project {
    root: PathBuf,
    development: Option<PathBuf>,
    observer: Option<PathBuf>,
}

struct Bound {
    state: PathBuf,
    development: Option<PathBuf>,
    registry: Option<PathBuf>,
    observer: Option<PathBuf>,
}

fn absolute(path: &Path) -> io::Result<PathBuf> {
    if !path.is_absolute() {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    path.canonicalize()
}

fn bind(config: &Path, cwd: &Path) -> io::Result<Option<Bound>> {
    let config = absolute(config)?;
    let parent = config.parent().ok_or(io::ErrorKind::InvalidInput)?;
    let cwd = absolute(cwd)?;
    if config.metadata()?.len() > 65536 {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let projects: Projects = serde_json::from_reader(fs::File::open(&config)?.take(65537))?;
    let mut selected = None;
    for project in projects.roots {
        let root = absolute(&project.root)?;
        if !root.is_dir()
            || root.parent().is_none()
            || parent.starts_with(&root)
            || root.starts_with(parent)
        {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        if root != cwd {
            continue;
        }
        if selected.is_some() {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        let key = Sha256::digest(root.as_os_str().as_encoded_bytes());
        let state = parent.join(format!("desk-{key:x}"));
        selected = Some(Bound {
            state,
            development: project.development,
            registry: projects.registry.clone(),
            observer: project.observer,
        });
    }
    Ok(selected)
}

fn desk_path(state: &Path) -> Result<PathBuf, String> {
    let invalid = || "private state unavailable".to_owned();
    if !state.exists() {
        let builder = fs::DirBuilder::new();
        #[cfg(unix)]
        let builder = {
            use std::os::unix::fs::DirBuilderExt;
            let mut builder = builder;
            builder.mode(0o700);
            builder
        };
        if let Err(e) = builder.create(state)
            && e.kind() != io::ErrorKind::AlreadyExists
        {
            return Err(invalid());
        }
    }
    if !state.is_dir()
        || state.is_symlink()
        || state.canonicalize().map_err(|_| invalid())? != state
    {
        return Err(invalid());
    }
    for name in ["desk.db", "desk.db-shm", "desk.db-wal", "desk.db-journal"] {
        let path = state.join(name);
        if path.is_symlink()
            || (path.exists()
                && (!path.is_file() || path.canonicalize().map_err(|_| invalid())? != path))
        {
            return Err(invalid());
        }
    }
    Ok(state.join("desk.db"))
}

fn brief(path: &Path) -> Option<Value> {
    let exe = absolute(path).ok()?;
    let mut cmd = Command::new(&exe);
    cmd.arg("brief").current_dir(exe.parent()?).env_clear();
    for key in ["SystemRoot", "WINDIR", "TEMP", "TMP", "LANG"] {
        if let Some(value) = env::var_os(key) {
            cmd.env(key, value);
        }
    }
    let result = capture_with_timeout(cmd, Duration::from_secs(5))?;
    project_counts(&serde_json::from_slice(&result).ok()?)
}

fn project_counts(data: &Value) -> Option<Value> {
    let mut counts = json!({});
    let mut total = 0u64;
    for key in [
        "UNKNOWN",
        "RUNNING",
        "DONE",
        "WAITING",
        "FAILED",
        "CANCELLED",
        "STALLED",
    ] {
        let n = data["counts"][key].as_u64().unwrap_or(0);
        total = total.checked_add(n)?;
        counts[key] = json!(n);
    }
    if total != data["jobs"].as_u64()? {
        return None;
    }
    let checked = data["checked_at"].as_u64()?;
    let fresh = data["snapshot_fresh"] == true
        && data["ledger_complete"] == true
        && control::now()
            .checked_sub(checked)
            .is_some_and(|age| age <= 120);
    if !fresh {
        counts = json!({"UNKNOWN":total})
    }
    Some(
        json!({"checked_at":checked,"snapshot_at":data["snapshot_at"].as_u64(),"jobs":total,"counts":counts,"fresh":fresh}),
    )
}

fn fleet(path: &Path) -> Value {
    let view = monitor::read(path);
    let mut accounts = vec![];
    for entry in view["accounts"].as_array().into_iter().flatten().take(64) {
        let Some(driver @ ("agy" | "claude" | "codex" | "grok")) = entry["driver"].as_str() else {
            continue;
        };
        let mut windows = vec![];
        for w in entry["windows"].as_array().into_iter().flatten().take(16) {
            let pool = w["pool"].as_str().filter(|v| {
                matches!(
                    *v,
                    "Gemini Models" | "Claude and GPT models" | "*" | "Google AI Ultra"
                )
            });
            let name = w["name"]
                .as_str()
                .filter(|v| matches!(*v, "5h" | "weekly" | "daily" | "monthly"));
            let reset = w["reset"].as_u64();
            let remaining = w["remaining"].as_f64().filter(|n| {
                (0.0..=1.0).contains(n)
                    && view["accounts_stale"] == false
                    && entry["signed_in"] == true
                    && reset.is_none_or(|t| t > control::now())
            });
            windows.push(json!({"pool":pool,"window":name,"remaining":remaining,"reset":reset}));
        }
        accounts.push(json!({"driver":driver,"slot":entry["slot"]["number"].as_u64(),"changed":entry["changed"]==true,
            "signed_in":entry["signed_in"].as_bool(),"windows":windows}));
    }
    let peers = view["peers"].as_array();
    json!({"peers":peers.map(Vec::len),"online":peers.map(|rows|rows.iter().filter(|p|p["online"]==true).count()),
        "stale":view["stale"]!=false,"accounts_stale":view["accounts_stale"]!=false,
        "accounts_at":view["accounts_at"].as_u64(),"accounts":accounts})
}

fn main() -> Result<(), String> {
    let mut args = env::args_os().skip(1);
    let usage = "crew-project <absolute profiles.json> <actor> [worker|relay|relay-once|develop-init|develop|develop-once]";
    let config = PathBuf::from(args.next().ok_or(usage)?);
    let actor = args
        .next()
        .and_then(|v| v.into_string().ok())
        .filter(|s| {
            !s.is_empty()
                && s.len() <= 64
                && s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b))
        })
        .ok_or(usage)?;
    let role = match args.next() {
        None => "lead",
        Some(v) if v == "worker" && args.next().is_none() => "worker",
        Some(v) if v == "relay" && args.next().is_none() => "relay",
        Some(v) if v == "relay-once" && args.next().is_none() => "relay-once",
        Some(v) if v == "develop" && args.next().is_none() => "develop",
        Some(v) if v == "develop-once" && args.next().is_none() => "develop-once",
        Some(v) if v == "develop-init" && args.next().is_none() => "develop-init",
        _ => return Err(usage.into()),
    };
    let cwd = env::current_dir().map_err(|_| "workspace unavailable")?;
    let Some(bound) = bind(&config, &cwd).map_err(|_| "invalid local project configuration")?
    else {
        if role.starts_with("relay") || role.starts_with("develop") {
            return Err("unbound relay".into());
        }
        let tools = Protocol::read_only(&[(
            "status",
            "No configured project at this working directory. Open the registered project root.",
            &[],
        )]);
        return protocol::serve(tools, |_, _| Ok(json!({"bound":false,"mine":false})))
            .map_err(|_| "stdio unavailable".into());
    };
    if role.starts_with("relay") {
        let registry = bound
            .registry
            .as_deref()
            .filter(|p| pocketcrew_core::distribution::enabled(p))
            .ok_or("worker registry missing")?;
        let mut journal = Journal::open(&desk_path(&bound.state)?, &actor, "worker", 90)?;
        env::set_current_dir(&bound.state).map_err(|_| "relay directory unavailable")?;
        return journal.relay(registry, role == "relay-once");
    }
    let development = bound
        .development
        .as_deref()
        .filter(|_| role == "lead" || role.starts_with("develop"))
        .map(|path| {
            if !path.is_absolute() {
                return Err(String::from("absolute development policy required"));
            }
            pocketcrew_core::runner::Policy::development(path, &cwd)
        })
        .transpose()?;
    if role.starts_with("develop") {
        let policy = development.ok_or("project development not enabled")?;
        if role == "develop-init" {
            let base = pocketcrew_core::candidate::initialize(
                policy.repository.as_deref().ok_or("missing repository")?,
            )?;
            println!("{}", json!({"integration":base}));
            return Ok(());
        }
        let registry = bound
            .registry
            .as_deref()
            .filter(|p| pocketcrew_core::distribution::enabled(p))
            .ok_or("worker registry missing")?;
        let db = desk_path(&bound.state)?;
        env::set_current_dir(&bound.state).map_err(|_| "state unavailable")?;
        let result = pocketcrew_core::runner::run(&db, registry, policy, role == "develop")?;
        println!("{result}");
        return Ok(());
    }
    let source = (role == "lead")
        .then(|| situation::Source::find(&config, &cwd))
        .flatten();
    let mut protocol = Protocol::coordination(role);
    if development.is_some() {
        protocol = protocol.with_development()
    }
    let registry = bound
        .registry
        .as_deref()
        .filter(|p| pocketcrew_core::distribution::enabled(p));
    if registry.is_some() {
        protocol = protocol.with_distribution(role)
    }
    let accounts = bound
        .registry
        .as_deref()
        .filter(|p| role == "lead" && p.is_absolute() && monitor::accounts::read(p).is_ok());
    if accounts.is_some() {
        protocol = protocol.with_project_reports(&[(
            "account_ledger",
            "Read device logins and shared quota windows. No lease, secrets or execution.",
        )]);
    }
    if source.is_some() {
        protocol = protocol.with_project_reports(situation::TOOLS);
    }
    let mut desk = None;
    protocol::serve(protocol, |name, args| {
        if name == "worker_pool" {
            return pocketcrew_core::distribution::pool(
                registry.ok_or("missing registry")?,
                &bound.state.join("desk.db"),
                args["device"].as_str(),
            );
        }
        if name == "account_ledger" {
            return monitor::accounts::read(accounts.ok_or("missing registry")?);
        }
        if name.starts_with("project_") {
            let source = source.as_ref().ok_or("source unavailable")?;
            return source.report(name);
        }
        if name == "observe" {
            return Ok(
                json!({"mode":if development.is_some(){"scoped_development"}else{"coordination_only"},"execution":development.is_some(),"release":false,
                "fleet":bound.registry.as_deref().filter(|p|p.is_absolute()).map(fleet),
                "project":bound.observer.as_deref().and_then(brief)}),
            );
        }
        if desk.is_none() {
            desk = Some(Journal::open(&desk_path(&bound.state)?, &actor, role, 90)?);
        }
        let journal = desk.as_mut().ok_or("desk unavailable")?;
        if name == "develop" {
            return development
                .as_ref()
                .ok_or("development not enabled")?
                .submit(journal, args);
        }
        if name == "status" {
            let mut state = if role == "lead" {
                journal.local("lead_sync", json!({}))?
            } else {
                journal.call("status", args)?
            };
            state["bound"] = json!(true);
            state["mode"] = json!(if development.is_some() {
                "scoped_development"
            } else {
                "coordination_only"
            });
            state["execution"] = json!(development.is_some());
            state["release"] = json!(false);
            return Ok(state);
        }
        if let Some(path) = registry
            && matches!(
                name,
                "worker_ready"
                    | "worker_distribute"
                    | "task_claim"
                    | "task_decide"
                    | "task_review"
                    | "task_report"
            )
        {
            return journal.routed(path, name, args);
        }
        journal.call(name, args)
    })
    .map_err(|_| "stdio unavailable".into())
}
