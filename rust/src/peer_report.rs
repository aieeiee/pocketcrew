//! Approved, read-only peer observations. A peer is never an SSH endpoint.
use crate::{bootstrap, pairing::Pairing, provider, resources::valid_alias, slots::Slots};
use rusqlite::params;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::path::Path;

pub fn report() -> Result<Value, String> {
    let env = bootstrap::environment()?;
    let mut result = bootstrap::identity()?;
    let tools: Vec<_> = env["tools"]
        .as_array()
        .ok_or("tools")?
        .iter()
        .map(|t| json!({"id":t["id"],"name":t["name"],"installed":t["installed"]}))
        .collect();
    result["tools"] = json!(tools);
    // Export counts by state, never conversation IDs or login details.
    let found = provider::discover();
    let providers: Vec<_> = found
        .into_iter()
        .map(|f| {
            let obs = f.observation.as_ref();
            let account = obs
                .and_then(|o| o.identity.as_deref())
                .and_then(|id| id.get(..12));
            json!({"driver":f.driver,"primary":f.profile.is_none(),"signed_in":obs.map(|o|o.signed_in),"account":account})
        })
        .collect();
    let observation = crate::pairing::local_observation();
    let sessions: Vec<_> = observation["sessions"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|s| json!({"driver":s["driver"],"state":s["state"]}))
        .collect();
    result["providers"] = json!(providers);
    result["relay_v1"] = json!(true);
    result["sessions"] = json!(sessions);
    Ok(result)
}

#[derive(Deserialize, Serialize)]
struct Tool {
    id: String,
    name: String,
    installed: bool,
}
#[derive(Deserialize, Serialize)]
struct Provider {
    #[serde(default)]
    primary: bool,
    driver: String,
    signed_in: Option<bool>,
    account: Option<String>,
}
#[derive(Deserialize, Serialize)]
struct Session {
    driver: String,
    state: String,
}
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ReportedVolume {
    target: String,
    free_bytes: Option<u64>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ReportedCapacity {
    sampled_at: u64,
    cpu_percent: Option<u64>,
    available_memory_bytes: Option<u64>,
    commit_remaining_bytes: Option<u64>,
    paged_pool_bytes: Option<u64>,
    nonpaged_pool_bytes: Option<u64>,
    volumes: Vec<ReportedVolume>,
    state: String,
    reason: Option<String>,
    enforced: bool,
    allowed: bool,
}

impl ReportedCapacity {
    fn valid(&self) -> bool {
        self.sampled_at > 0
            && self.cpu_percent.is_none_or(|n| n <= 100)
            && self.volumes.len() == 3
            && ["registry", "temp", "home"]
                .iter()
                .all(|target| self.volumes.iter().any(|v| v.target == *target))
            && matches!(
                self.reason.as_deref(),
                None | Some(
                    "capacity_invalid_policy"
                        | "capacity_disk"
                        | "capacity_memory"
                        | "capacity_commit"
                        | "capacity_unknown"
                        | "capacity_cpu"
                )
            )
            && match self.state.as_str() {
                "normal" => self.allowed && self.reason.is_none(),
                "warning" => self.allowed && !self.enforced && self.reason.is_some(),
                "hold" => !self.allowed && self.enforced && self.reason.is_some(),
                _ => false,
            }
    }
}

#[derive(Deserialize, Serialize)]
struct Observation {
    #[serde(default)]
    relay_v1: bool,
    id: String,
    name: String,
    os: String,
    arch: String,
    tools: Vec<Tool>,
    providers: Vec<Provider>,
    sessions: Vec<Session>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    capacity: Option<ReportedCapacity>,
}
fn public(s: &str) -> bool {
    !s.trim().is_empty() && s.len() <= 512 && !s.chars().any(char::is_control)
}
fn hex(s: &str, n: usize) -> bool {
    s.len() == n && s.bytes().all(|c| c.is_ascii_hexdigit())
}
fn validated(data: Value, peer: &Value) -> Option<Observation> {
    let r: Observation = serde_json::from_value(data).ok()?;
    if !hex(&r.id, 32)
        || peer["id"] != r.id
        || peer["name"] != r.name
        || peer["os"] != r.os
        || peer["arch"] != r.arch
        || !public(&r.name)
        || !valid_alias(&r.os)
        || !valid_alias(&r.arch)
        || r.capacity.as_ref().is_some_and(|c| !c.valid())
        || r.tools.len() > 256
        || r.providers.len() > 128
        || r.sessions.len() > 1024
        || r.tools
            .iter()
            .any(|t| !public(&t.name) || !valid_alias(&t.id))
        || r.providers
            .iter()
            .any(|p| !valid_alias(&p.driver) || p.account.as_ref().is_some_and(|id| !hex(id, 12)))
        || r.sessions.iter().any(|s| {
            !valid_alias(&s.driver) || !matches!(s.state.as_str(), "live" | "history" | "process")
        })
    {
        return None;
    }
    Some(r)
}

pub(crate) fn sanitize(data: Value, peer: &Value) -> Option<Value> {
    validated(data, peer).map(|r| json!(r))
}

const SCHEMA:&str="CREATE TABLE IF NOT EXISTS recent_peers (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, os TEXT NOT NULL, arch TEXT NOT NULL, updated INTEGER NOT NULL
) STRICT;";
pub fn history(slots: &Slots) -> rusqlite::Result<Vec<Value>> {
    if !slots.db.table_exists(None, "recent_peers")? {
        return Ok(Vec::new());
    }
    let mut query = slots
        .db
        .prepare("SELECT id,name,os,arch,updated FROM recent_peers ORDER BY updated DESC,id")?;
    query.query_map([],|r|Ok(json!({"id":r.get::<_,String>(0)?,"name":r.get::<_,String>(1)?,"os":r.get::<_,String>(2)?,"arch":r.get::<_,String>(3)?,"updated":r.get::<_,u64>(4)?})))?.collect()
}
pub fn recent(path: &Path) -> Result<Vec<Value>, String> {
    if !path.is_file() {
        return Ok(Vec::new());
    }
    history(&Slots::open_read(path)?).map_err(|_| "Device history unavailable".into())
}
pub fn forget(slots: &Slots, id: &str) -> Result<(), String> {
    if !hex(id, 32) {
        return Err("invalid device".into());
    }
    slots
        .db
        .execute("DELETE FROM recent_peers WHERE id=?1", [id])
        .map_err(|_| "history")?;
    Ok(())
}
pub fn status(pair: &Pairing, slots: &Slots) -> Result<Value, String> {
    let mut view = pair.status();
    if view["role"] == "lead"
        && view["phase"] == "linked"
        && let Some(snapshot) = pair.snapshot()
    {
        let device = validated(snapshot, &view["peer"]).ok_or("invalid report")?;
        let stamp = view["updated"].as_u64().ok_or("missing timestamp")?;
        let saved = history(slots).map_err(|_| "history")?;
        if !saved
            .iter()
            .any(|r| r["id"] == device.id && r["updated"] == stamp)
        {
            slots.db.execute_batch(SCHEMA).map_err(|_| "history")?;
            slots.db.execute("INSERT INTO recent_peers VALUES(?1,?2,?3,?4,?5) ON CONFLICT(id) DO UPDATE SET name=excluded.name,os=excluded.os,arch=excluded.arch,updated=excluded.updated WHERE updated<=excluded.updated",
             params![device.id,device.name,device.os,device.arch,stamp]).map_err(|_|"history")?;
        }
        view["device"] = json!(device);
    }
    view["history"] = json!(history(slots).map_err(|_| "history")?);
    Ok(view)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn capacity_contract_only_accepts_known_targets_and_reasons() {
        let report = crate::capacity::summary(&std::env::temp_dir().join("slots.db"));
        assert!(
            serde_json::from_value::<ReportedCapacity>(report.clone())
                .unwrap()
                .valid()
        );
        for (pointer, value) in [
            ("/volumes/0/target", json!("private-location")),
            ("/reason", json!("private-query")),
            ("/cpu_percent", json!(101)),
        ] {
            let mut modified = report.clone();
            *modified.pointer_mut(pointer).unwrap() = value;
            assert!(
                !serde_json::from_value::<ReportedCapacity>(modified)
                    .unwrap()
                    .valid()
            );
        }
    }
    #[test]
    fn only_expected_identity_and_display_fields_cross_into_dashboard() {
        let peer = json!({"id":"a".repeat(32),"name":"New device","os":"linux","arch":"x86_64"});
        let mut sample = peer.clone();
        sample["tools"] = json!([{"id":"git","name":"Git","installed":false,"url":"redacted"}]);
        sample["providers"] = json!([]);
        sample["sessions"] = json!([{"state":"history","driver":"example","id":"redacted"}]);
        sample["host"] = json!("redacted");
        let cleaned = validated(sample.clone(), &peer).unwrap();
        assert!(!json!(cleaned).to_string().contains("redacted"));
        sample["id"] = json!("f".repeat(32));
        assert!(validated(sample, &peer).is_none());
    }
}
