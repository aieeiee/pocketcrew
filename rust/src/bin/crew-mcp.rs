use pocketcrew_core::{protocol, slots::Slots};

use pocketcrew_core::journal::Journal;
use std::{env, path::PathBuf};

const USAGE: &str = "crew-mcp --db <absolute path> --actor <stable alias> --role lead|worker [--ttl 300] [--auto-lead] [--slots <absolute path>] [--agy-account ALIAS --agy-model ID]";

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = env::args_os().skip(1);
    let (mut db, mut actor, mut role, mut ttl) = (None, None, None, None);
    let mut auto_lead = false;
    let mut slots = env::var_os("CREW_SLOTS").map(PathBuf::from);
    let (mut account, mut model) = (None, None);
    while let Some(flag) = args.next() {
        if flag == "--help" {
            eprintln!("{USAGE}");
            return Ok(());
        }
        if flag == "--auto-lead" && !auto_lead {
            auto_lead = true;
            continue;
        }
        let value = args.next().ok_or(USAGE)?;
        match flag.to_str() {
            Some("--agy-account") if account.is_none() => {
                account = Some(value.into_string().map_err(|_| USAGE)?)
            }
            Some("--agy-model") if model.is_none() => {
                model = Some(value.into_string().map_err(|_| USAGE)?)
            }
            Some("--slots") => slots = Some(PathBuf::from(value)),
            Some("--db") if db.is_none() => db = Some(PathBuf::from(value)),
            Some("--actor") if actor.is_none() => {
                actor = Some(value.into_string().map_err(|_| USAGE)?)
            }
            Some("--role") if role.is_none() => {
                role = Some(value.into_string().map_err(|_| USAGE)?)
            }
            Some("--ttl") if ttl.is_none() => {
                ttl = Some(value.to_str().ok_or(USAGE)?.parse::<u64>()?)
            }
            _ => return Err(USAGE.into()),
        }
    }
    let db = db.filter(|p| p.is_absolute()).ok_or(USAGE)?;
    let actor = actor
        .filter(|a| {
            !a.trim().is_empty()
                && a.trim() == a
                && a.chars().count() <= 96
                && !a.chars().any(char::is_control)
        })
        .ok_or(USAGE)?;
    let role = role
        .filter(|s| matches!(s.as_str(), "lead" | "worker"))
        .ok_or(USAGE)?;
    if auto_lead && role != "lead" {
        return Err(USAGE.into());
    }
    let ttl = ttl.unwrap_or(if auto_lead { 90 } else { 300 });
    if !(5..=3600).contains(&ttl) {
        return Err(USAGE.into());
    }
    let binding = match (account, model) {
        (Some(alias), Some(id)) if role == "worker" => {
            Some(pocketcrew_core::resources::Binding::new(alias, id)?)
        }
        (None, None) => None,
        _ => return Err(USAGE.into()),
    };
    let registry = slots.unwrap_or_else(|| db.with_file_name("slots.db"));
    if role == "lead" && (!registry.is_absolute() || registry == db) {
        return Err(USAGE.into());
    }
    let mut observation = (role == "lead").then(pocketcrew_core::capacity::Observation::start);
    let mut journal = Journal::open(&db, &actor, &role, ttl)?;
    if let Some(binding) = binding {
        journal.bind_agy(binding)?;
    }
    protocol::serve(
        protocol::Protocol::configured(&role, auto_lead),
        |name, args| {
            if auto_lead && name == "status" {
                return journal.local("lead_sync", serde_json::json!({}));
            }
            if name == "peer_job" && role == "lead" {
                return journal.peer_job(&registry, args);
            }
            if name == "observe"
                && let Some(observation) = &mut observation
            {
                let mut report = pocketcrew_core::monitor::observe(&registry, args)?;
                report["capacity"] = observation.summary(&registry);
                return Ok(report);
            }
            if name == "quota_history" && role == "lead" {
                return Ok(pocketcrew_core::monitor::history(&registry));
            }
            if name == "devices" && role == "lead" {
                let report = pocketcrew_core::devices::list(&registry)?;
                let mut output = serde_json::json!({"devices":report["devices"]});
                let saved = pocketcrew_core::pairing::saved(&registry)?;
                if !saved.is_empty() {
                    output["saved_peers"] = serde_json::json!(saved);
                }
                let recent = pocketcrew_core::peer_report::recent(&registry)?;
                if !recent.is_empty() {
                    output["recent_peers"] = serde_json::json!(recent);
                }
                return Ok(output);
            }
            if name == "fleet" && role == "lead" {
                return pocketcrew_core::control::summary(&registry);
            }
            if name == "slots" && role == "lead" {
                let rows = match registry.try_exists() {
                    Ok(true) => Slots::read(&registry)?,
                    Ok(false) => Vec::new(),
                    Err(_) => return Err("slot registry unavailable".into()),
                };
                return Ok(serde_json::json!({"slots": rows}));
            }
            journal.call(name, args)
        },
    )
}
