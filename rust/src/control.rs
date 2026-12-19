//! Shared connection state for CLI, MCP and the optional local dashboard.
use crate::fleet::{Entry, Fleet, Key};
use serde_json::{Value, json};
use std::{
    path::Path,
    time::{SystemTime, UNIX_EPOCH},
};

pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

pub fn entry(fleet: &Fleet, key: &Key) -> Result<Entry, String> {
    fleet
        .list(now())?
        .into_iter()
        .find(|e| crate::fleet::same_slot(&e.key, key))
        .ok_or_else(|| "No CLI connected to this slot".into())
}

pub fn summary(path: &Path) -> Result<Value, String> {
    let now = now();
    let entries = if path.try_exists().map_err(|_| "Slot registry unavailable")? {
        Fleet::read(path, now)?
    } else {
        Vec::new()
    };
    let mut rows = Vec::new();
    let busy: Vec<_> = entries
        .iter()
        .filter(|e| e.busy_until.is_some())
        .filter_map(|e| Some((e.observation.as_ref()?.identity.clone()?, e.busy_until?)))
        .collect();
    for mut row in entries {
        if let Some(id) = row.observation.as_ref().and_then(|o| o.identity.as_ref()) {
            row.busy_until = busy
                .iter()
                .filter(|(i, _)| i == id)
                .map(|(_, t)| *t)
                .max()
                .or(row.busy_until);
        }
        if let Some(obs) = &mut row.observation
            && obs.telemetry_at.is_some()
        {
            obs.windows
                .retain(|w| w.reset.is_some_and(|reset| reset > now));
            if obs.windows.is_empty() {
                obs.telemetry_at = None;
            }
        }
        let state = if row.busy_until.is_some() {
            "busy"
        } else if let (Some(at), Some(obs)) = (row.observed_at, &row.observation) {
            if at > now || now - at > 600 {
                "stale"
            } else if !obs.signed_in {
                "offline"
            } else if !obs.executable {
                "observe_only"
            } else if crate::fleet::available(&row, now) {
                "available"
            } else if obs
                .windows
                .iter()
                .any(|w| w.reset.is_some_and(|t| t <= now))
            {
                "refresh"
            } else if obs.windows.iter().any(|w| w.remaining == Some(0.0)) {
                "limited"
            } else {
                "unknown"
            }
        } else {
            "pending"
        };
        let mut data = serde_json::to_value(row).map_err(|_| "Invalid slot data")?;
        if let Some(o) = data["observation"].as_object_mut() {
            o.remove("identity");
        }
        data["state"] = json!(state);
        rows.push(data);
    }
    Ok(json!({"connections":rows,"now":now}))
}

pub fn refresh(fleet: &mut Fleet, item: &Entry) -> Result<(), String> {
    if item.busy_until.is_some_and(|t| t > now()) {
        return Err("Slot is busy".into());
    }
    let at = now();
    match crate::node::probe(&item.endpoint) {
        Ok(mut observation) => {
            let current = entry(fleet, &item.key)?;
            if current.endpoint != item.endpoint {
                return Err("Slot was reconnected while probing".into());
            }
            crate::statusline::merge(&current, &mut observation, now());
            fleet.observe(&item.key, &item.endpoint, &observation, at)
        }
        Err(reason) => {
            let failed = crate::fleet::Observation {
                telemetry_at: None,
                signed_in: false,
                identity: None,
                executable: false,
                models: Vec::new(),
                windows: Vec::new(),
                note: "CLI or host unavailable. Check the official login and refresh.".into(),
            };
            fleet.observe(&item.key, &item.endpoint, &failed, at)?;
            Err(reason)
        }
    }
}

pub fn authenticate(
    fleet: &mut Fleet,
    item: &Entry,
    logout: bool,
    dedicated: bool,
) -> Result<(), String> {
    use std::io::IsTerminal;
    if !std::io::stdin().is_terminal()
        || !std::io::stdout().is_terminal()
        || !std::io::stderr().is_terminal()
    {
        return Err(
            "Authentication requires a local interactive terminal with no redirection".into(),
        );
    }
    if dedicated
        && (item.endpoint.driver != "agy"
            || item.endpoint.host.is_none()
            || item.endpoint.profile.is_some())
    {
        return Err("Dedicated login requires an AGY SSH connection without a profile".into());
    }
    if !dedicated && item.endpoint.profile.is_none() {
        return Err("Use the official CLI for an existing shared login".into());
    }
    let lock = fleet.lock_profile(&item.key, &item.endpoint, 900, now())?;
    let result = if dedicated {
        crate::node::dedicated_agy(&item.endpoint, logout)
    } else {
        crate::node::auth(&item.endpoint, logout)
    };
    fleet.release(&lock)?;
    result?;
    refresh(fleet, item)
}
