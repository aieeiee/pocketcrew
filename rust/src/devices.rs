//! A node identifies a PocketCrew installation, never a network address or a password.
use crate::{
    control::now,
    fleet::{Endpoint, Fleet, Key, validate_endpoint},
    node,
    provider::{self, Found},
    resources::valid_alias,
    session_inventory::{self, Session},
    slots::Slots,
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    env, fs,
    path::{Path, PathBuf},
    time::Duration,
};

const EXPIRED: &str = "Refresh the device first";
const CHANGED: &str = "Device identity changed; check the SSH alias";
const BUSY: &str = "Device registry busy";
fn db_error(_: rusqlite::Error) -> String {
    BUSY.into()
}
fn home() -> Result<PathBuf, String> {
    env::home_dir()
        .filter(|p| p.is_absolute())
        .ok_or("No home directory".into())
}

fn installation_at(dir: &Path) -> Result<String, String> {
    let err = "Cannot identify this PocketCrew installation";
    if !dir.is_dir() {
        fs::create_dir_all(dir).map_err(|_| err)?;
    }
    let path = dir.join("node-id.db");
    if dir.is_symlink() || path.is_symlink() {
        return Err(err.into());
    }
    let db = Connection::open(path).map_err(db_error)?;
    db.busy_timeout(Duration::from_secs(4)).map_err(db_error)?;
    db.execute_batch("CREATE TABLE IF NOT EXISTS installation(singleton INTEGER PRIMARY KEY CHECK(singleton=1),id TEXT NOT NULL);
        INSERT OR IGNORE INTO installation VALUES(1,lower(hex(randomblob(16))));").map_err(db_error)?;
    db.query_row("SELECT id FROM installation WHERE singleton=1", [], |r| {
        r.get(0)
    })
    .map_err(db_error)
}
pub(crate) fn installation() -> Result<String, String> {
    installation_at(&home()?.join(".pocketcrew"))
}
pub(crate) fn verify(expected: Option<&str>) -> Result<(), String> {
    if let Some(id) = expected
        && id != installation()?
    {
        return Err(CHANGED.into());
    }
    Ok(())
}

#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct Inventory {
    pub id: String,
    pub name: String,
    pub os: String,
    pub arch: String,
    pub providers: Vec<Found>,
    pub sessions: Vec<Session>,
}
pub(crate) fn inspect() -> Result<Inventory, String> {
    inspect_local(false)
}

fn inspect_local(background: bool) -> Result<Inventory, String> {
    let id = installation()?;
    let name = env::var("COMPUTERNAME")
        .ok()
        .filter(|_| cfg!(windows))
        .or_else(|| {
            std::process::Command::new("/bin/hostname")
                .output()
                .ok()
                .filter(|r| r.status.success())
                .and_then(|r| String::from_utf8(r.stdout).ok())
        })
        .unwrap_or_else(|| env::consts::OS.to_owned());
    let providers = provider::discovery::scan(background);
    let sessions = session_inventory::sessions();
    Ok(Inventory {
        id,
        name: name.trim().chars().take(128).collect(),
        os: env::consts::OS.into(),
        arch: env::consts::ARCH.into(),
        providers,
        sessions,
    })
}
fn aliases(config: &str) -> Vec<String> {
    let mut list = Vec::new();
    for line in config.lines() {
        let mut parts = line
            .split('#')
            .next()
            .unwrap_or("")
            .split([' ', '\t', '='])
            .filter(|s| !s.is_empty());
        if !parts.next().is_some_and(|s| s.eq_ignore_ascii_case("host")) {
            continue;
        }
        for word in parts {
            let alias = word.trim_matches('"');
            if valid_alias(alias)
                && !alias.contains("..")
                && !crate::slots::looks_private(alias)
                && !list
                    .iter()
                    .any(|old: &String| old.eq_ignore_ascii_case(alias))
            {
                list.push(alias.to_owned());
                if list.len() == 256 {
                    return list;
                }
            }
        }
    }
    list
}
pub fn hosts() -> Vec<String> {
    home()
        .ok()
        .and_then(|p| fs::read_to_string(p.join(".ssh/config")).ok())
        .map(|s| aliases(&s))
        .unwrap_or_default()
}
pub fn trusted(host: &str) -> Result<(), String> {
    if !hosts().iter().any(|h| h == host) {
        return Err("Choose a configured SSH alias".into());
    }
    Ok(())
}
pub(crate) fn name(d: &str) -> Result<&'static str, String> {
    match d {
        "claude" => Ok("Claude"),
        "codex" => Ok("Codex"),
        "agy" => Ok("AGY"),
        "grok" => Ok("Grok"),
        _ => Err("Unknown provider".into()),
    }
}
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS discovered_nodes(
  id TEXT PRIMARY KEY, route TEXT UNIQUE COLLATE NOCASE NOT NULL,
  at INTEGER NOT NULL, snapshot TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS device_pins(
  slot INTEGER PRIMARY KEY REFERENCES fleet(slot) ON DELETE CASCADE,
  node TEXT NOT NULL REFERENCES discovered_nodes(id),
  identity TEXT
) STRICT;";
fn endpoint(host: Option<&str>, item: &Found) -> Endpoint {
    Endpoint {
        driver: item.driver.clone(),
        profile: item.profile.clone(),
        host: host.map(str::to_owned),
    }
}
fn parse(s: &str) -> Result<Inventory, String> {
    serde_json::from_str(s).map_err(|_| "Invalid device record".into())
}

fn save(path: &Path, host: Option<&str>, at: u64, report: Inventory) -> Result<Value, String> {
    if report.id.len() != 32
        || !report.id.bytes().all(|b| b.is_ascii_hexdigit())
        || report.providers.len() > 128
        || report.sessions.len() > 1024
        || report.name.len() > 512
        || report.name.chars().any(char::is_control)
        || !valid_alias(&report.os)
        || !valid_alias(&report.arch)
    {
        return Err("Invalid device".into());
    }
    for item in &report.providers {
        validate_endpoint(&endpoint(host, item))?;
        if let Some(obs) = &item.observation {
            crate::fleet::validate_observation(obs)?
        }
    }
    let json = serde_json::to_string(&report).map_err(|_| BUSY)?;
    let mut slots = Slots::open(path)?;
    let tx = slots
        .db
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(db_error)?;
    let route = host.unwrap_or("");
    let old: Option<String> = tx
        .query_row(
            "SELECT id FROM discovered_nodes WHERE route=?1",
            [route],
            |r| r.get(0),
        )
        .optional()
        .map_err(db_error)?;
    if old.as_ref().is_some_and(|id| id != &report.id) {
        return Err(CHANGED.into());
    }
    let prior: Option<(String, u64)> = tx
        .query_row(
            "SELECT route,at FROM discovered_nodes WHERE id=?1",
            [&report.id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()
        .map_err(db_error)?;
    if let Some((old_route, old_at)) = prior {
        if old_at > at {
            return Err(EXPIRED.into());
        }
        if old_route != route {
            if old_route.is_empty() || route.is_empty() {
                return Err("This device is already connected locally or via SSH".into());
            }
            let busy: bool = tx
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM fleet WHERE host=?1 AND busy_until>unixepoch())",
                    [&old_route],
                    |r| r.get(0),
                )
                .map_err(db_error)?;
            if busy {
                return Err("Device is busy".into());
            }
            tx.execute("UPDATE fleet SET host=?1 WHERE slot IN (SELECT slot FROM device_pins WHERE node=?2)",params![route,report.id]).map_err(db_error)?;
        }
    }
    tx.execute("INSERT INTO discovered_nodes VALUES(?1,?2,?3,?4) ON CONFLICT(id) DO UPDATE SET route=excluded.route,at=excluded.at,snapshot=excluded.snapshot",params![report.id,route,at,json]).map_err(db_error)?;
    // Expire stale idle observations if a CLI disappeared or the probe timed out.
    tx.execute("UPDATE fleet SET observation=NULL, observed_at=NULL WHERE slot IN (SELECT slot FROM device_pins WHERE node=?1)
       AND (busy_until IS NULL OR busy_until<=?2) AND coalesce(observed_at,valid_from)<=?2
       AND NOT EXISTS(SELECT 1 FROM json_each(?3,'$.providers') p
          WHERE json_extract(p.value,'$.driver')=fleet.driver AND json_extract(p.value,'$.profile') IS fleet.profile
          AND json_extract(p.value,'$.observation') IS NOT NULL)",params![report.id,at,json]).map_err(db_error)?;
    tx.commit().map_err(db_error)?;
    let mut fleet = Fleet::open(path)?;
    let linked = fleet.list(now())?;
    for item in &report.providers {
        let ep = endpoint(host, item);
        if let Some(entry) = linked.iter().find(|e| e.endpoint == ep)
            && let Some(obs) = &item.observation
        {
            let mut obs = obs.clone();
            crate::statusline::merge(entry, &mut obs, now());
            let _ = fleet.observe(&entry.key, &ep, &obs, at);
        }
    }
    view(&slots.db, host, at, report)
}
fn view(db: &Connection, host: Option<&str>, at: u64, report: Inventory) -> Result<Value, String> {
    let mut providers = Vec::new();
    for p in &report.providers {
        let identity = p.observation.as_ref().and_then(|o| o.identity.as_deref());
        let account = identity
            .and_then(|id| id.get(..12))
            .map(|id| format!("{}·{}", p.driver, id));
        let slot:Option<Key>=db.query_row("SELECT s.provider,s.number FROM fleet f JOIN slots s ON s.seq=f.slot WHERE f.host IS ?1 AND f.driver=?2 AND f.profile IS ?3",params![host,p.driver,p.profile],|r|Ok(Key{provider:r.get(0)?,number:r.get(1)?})).optional().map_err(db_error)?;
        let expected:Option<String>=db.query_row("SELECT d.identity FROM fleet f JOIN device_pins d ON d.slot=f.slot WHERE f.host IS ?1 AND f.driver=?2 AND f.profile IS ?3",params![host,p.driver,p.profile],|r|r.get(0)).optional().map_err(db_error)?.flatten();
        let changed = identity
            .zip(expected.as_deref())
            .is_some_and(|(new, old)| new != old);
        providers.push(json!({"changed":changed,"driver":p.driver,"profile":p.profile,"signed_in":p.observation.as_ref().map(|o|o.signed_in),"account":account,"slot":slot,"windows":p.observation.as_ref().map(|o|&o.windows)}));
    }
    Ok(
        json!({"id":report.id,"name":report.name,"os":report.os,"arch":report.arch,"host":host,"at":at,"providers":providers,"sessions":report.sessions}),
    )
}

pub fn list(path: &Path) -> Result<Value, String> {
    let mut devices = Vec::new();
    if path.is_file() {
        let slots = Slots::open_read(path)?;
        if slots
            .db
            .table_exists(None, "discovered_nodes")
            .map_err(db_error)?
        {
            let mut st = slots
                .db
                .prepare("SELECT nullif(route,''),at,snapshot FROM discovered_nodes ORDER BY route")
                .map_err(db_error)?;
            let mut rows = st.query([]).map_err(db_error)?;
            while let Some(row) = rows.next().map_err(db_error)? {
                let host: Option<String> = row.get(0).map_err(db_error)?;
                devices.push(view(
                    &slots.db,
                    host.as_deref(),
                    row.get(1).map_err(db_error)?,
                    parse(&row.get::<_, String>(2).map_err(db_error)?)?,
                )?);
            }
        }
    }
    Ok(json!({"devices":devices,"hosts":hosts()}))
}

/// The dashboard must never infer permission to install from a failure string.
/// Only a failed remote inventory goes through the read-only installation check.
#[derive(Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum DiscoveryError {
    InvalidRoute,
    DeviceChanged,
    RegistryConflict,
    Busy,
    Unavailable,
    #[serde(untagged)]
    Remote(node::Diagnosis),
}

fn registry_error(error: String) -> DiscoveryError {
    match error.as_str() {
        CHANGED => DiscoveryError::DeviceChanged,
        BUSY | "Device is busy" => DiscoveryError::Busy,
        _ => DiscoveryError::RegistryConflict,
    }
}

pub(crate) fn monitor_local(path: &Path) -> Result<Value, String> {
    Fleet::open(path)?;
    let at = now();
    let report = inspect_local(true)?;
    let identities: Vec<_> = report
        .providers
        .iter()
        .map(|p| p.observation.as_ref().and_then(|o| o.identity.clone()))
        .collect();
    let mut view = save(path, None, at, report)?;
    for (row, id) in view["providers"]
        .as_array_mut()
        .unwrap()
        .iter_mut()
        .zip(identities)
    {
        row["local_identity"] = json!(id);
    }
    Ok(view)
}

pub fn discover(path: &Path, host: Option<&str>) -> Result<Value, DiscoveryError> {
    if let Some(h) = host {
        trusted(h).map_err(|_| DiscoveryError::InvalidRoute)?;
    }
    Fleet::open(path).map_err(registry_error)?;
    let at = now();
    let report = node::inventory(host).map_err(|_| match host {
        Some(h) => DiscoveryError::Remote(node::diagnose(h)),
        None => DiscoveryError::Unavailable,
    })?;
    save(path, host, at, report).map_err(registry_error)
}

#[derive(Deserialize, Debug)]
#[serde(deny_unknown_fields)]
pub struct Selection {
    pub id: String,
    pub driver: String,
    pub profile: Option<String>,
}
pub fn connect(path: &Path, input: Selection) -> Result<Key, String> {
    connect_inner(path, input, None)
}
pub fn link(path: &Path, key: Key, ep: Endpoint) -> Result<Key, String> {
    let slots = Slots::open_read(path)?;
    let id: String = slots
        .db
        .query_row(
            "SELECT id FROM discovered_nodes WHERE route=?1",
            [ep.host.as_deref().unwrap_or("")],
            |r| r.get(0),
        )
        .map_err(|_| EXPIRED)?;
    connect_inner(
        path,
        Selection {
            id,
            driver: ep.driver,
            profile: ep.profile,
        },
        Some(key),
    )
}
fn connect_inner(path: &Path, input: Selection, existing: Option<Key>) -> Result<Key, String> {
    let mut slots = Slots::open(path)?;
    let tx = slots
        .db
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(db_error)?;
    let (host, at, raw): (Option<String>, u64, String) = tx
        .query_row(
            "SELECT nullif(route,''),at,snapshot FROM discovered_nodes WHERE id=?1",
            [&input.id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()
        .map_err(db_error)?
        .ok_or(EXPIRED)?;
    if at > now() || now() - at > 600 {
        return Err(EXPIRED.into());
    }
    if let Some(h) = &host {
        trusted(h)?
    }
    let report = parse(&raw)?;
    let p = report
        .providers
        .iter()
        .find(|p| p.driver == input.driver && p.profile == input.profile)
        .ok_or(EXPIRED)?;
    let ep = endpoint(host.as_deref(), p);
    validate_endpoint(&ep)?;
    let provider = name(&p.driver)?;
    let identity = p.observation.as_ref().and_then(|o| o.identity.as_ref());
    let prior:Option<(i64,String,u64)>=tx.query_row("SELECT s.seq,s.provider,s.number FROM fleet f JOIN slots s ON s.seq=f.slot WHERE f.driver=?1 AND f.host IS ?2 AND f.profile IS ?3",params![ep.driver,ep.host,ep.profile],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).optional().map_err(db_error)?;
    if let Some((_, provider, number)) = prior {
        let matched = Key { provider, number };
        if existing
            .as_ref()
            .is_some_and(|k| !crate::fleet::same_slot(k, &matched))
        {
            return Err("Endpoint is already in use".into());
        }
        return Ok(matched);
    }
    let (seq, provider, number) = if let Some(k) = existing {
        let (seq, busy):(i64,bool)=tx.query_row("SELECT s.seq,coalesce(f.busy_until>unixepoch(),0) FROM slots s LEFT JOIN fleet f ON f.slot=s.seq WHERE s.provider_key=?1 AND s.number=?2",params![k.provider.to_lowercase(),k.number],|r|Ok((r.get(0)?,r.get(1)?))).map_err(db_error)?;
        if busy {
            return Err("Slot is busy".into());
        }
        let canonical = k.provider.to_lowercase();
        if ["claude", "codex", "agy", "grok"].contains(&canonical.as_str())
            && canonical != ep.driver
        {
            return Err("Provider mismatch".into());
        }
        tx.execute("DELETE FROM device_pins WHERE slot=?1", [seq])
            .map_err(db_error)?;
        tx.execute("DELETE FROM fleet WHERE slot=?1", [seq])
            .map_err(db_error)?;
        (seq, k.provider, k.number)
    } else {
        let key = provider.to_lowercase();
        let (provider,number):(String,u64)=tx.query_row("SELECT provider,number+1 FROM slots WHERE provider_key=?1 ORDER BY number DESC LIMIT 1",[&key],|r|Ok((r.get(0)?,r.get(1)?))).optional().map_err(db_error)?.unwrap_or((provider.to_string(),1));
        tx.execute("INSERT INTO slots(request_id,provider_key,provider,number) VALUES(lower(hex(randomblob(16))),?1,?2,?3)",params![key,provider,number]).map_err(db_error)?;
        (tx.last_insert_rowid(), provider, number)
    };
    let obs = p
        .observation
        .as_ref()
        .map(|o| serde_json::to_string(o).map_err(|_| BUSY))
        .transpose()?;
    tx.execute("INSERT INTO fleet(slot,driver,profile,host,observed_at,observation) VALUES(?1,?2,?3,?4,?5,?6)",params![seq,ep.driver,ep.profile,ep.host,obs.as_ref().map(|_|at),obs]).map_err(db_error)?;
    tx.execute(
        "INSERT INTO device_pins(slot,node,identity) VALUES(?1,?2,?3)",
        params![seq, report.id, identity],
    )
    .map_err(db_error)?;
    tx.commit().map_err(db_error)?;
    Ok(Key { provider, number })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn registration_errors_are_distinct_from_install_readiness() {
        for (code, expected) in [
            (registry_error(CHANGED.into()), "device_changed"),
            (registry_error(BUSY.into()), "busy"),
            (registry_error("node_missing".into()), "registry_conflict"),
            (DiscoveryError::InvalidRoute, "invalid_route"),
            (DiscoveryError::Unavailable, "unavailable"),
            (
                DiscoveryError::Remote(node::Diagnosis::NodeMissing),
                "node_missing",
            ),
            (
                DiscoveryError::Remote(node::Diagnosis::SshUnavailable),
                "ssh_unavailable",
            ),
        ] {
            assert_eq!(json!({"error":code}), json!({"error":expected}));
        }
    }

    #[test]
    fn configured_hosts_only() {
        assert_eq!(
            aliases(
                "Host one TWO # comment\nHOST=two\nHost * !ignored 10.* -evil\nHost three\nHostName bogus\n"
            ),
            ["one", "TWO", "three"]
        );
    }
    #[test]
    fn stable_installation_atomic_registration_and_conflicts() {
        let root = env::temp_dir().join(format!("pc-nodes-{}-{}", std::process::id(), now()));
        fs::create_dir(&root).unwrap();
        let path = root.join("fleet.db");
        let id = installation_at(&root).unwrap();
        assert_eq!(id, installation_at(&root).unwrap());
        Fleet::open(&path).unwrap();
        let sample = Inventory {
            id: id.clone(),
            name: "local".into(),
            arch: "x86_64".into(),
            os: "windows".into(),
            providers: vec![Found {
                driver: "claude".into(),
                profile: None,
                observation: None,
            }],
            sessions: Vec::new(),
        };
        save(&path, None, now(), sample.clone()).unwrap();
        let pick = || Selection {
            id: id.clone(),
            driver: "claude".into(),
            profile: None,
        };
        let (a, b) = std::thread::scope(|scope| {
            let left = scope.spawn(|| connect(&path, pick()).unwrap());
            let right = scope.spawn(|| connect(&path, pick()).unwrap());
            (left.join().unwrap(), right.join().unwrap())
        });
        assert_eq!(a, b);
        assert_eq!(a.number, 1);
        assert!(
            connect(
                &path,
                Selection {
                    driver: "not-detected".into(),
                    ..pick()
                }
            )
            .is_err()
        );
        assert_eq!(Slots::read(&path).unwrap().len(), 1);
        assert_eq!(
            list(&path).unwrap()["devices"][0]["providers"][0]["slot"]["number"],
            1
        );
        let mut other = sample.clone();
        other.id = "f".repeat(32);
        assert!(save(&path, None, now(), other).is_err());
        let mut fleet = Fleet::open(&path).unwrap();
        fleet.unbind(&a).unwrap();
        drop(fleet);
        assert!(list(&path).unwrap()["devices"][0]["providers"][0]["slot"].is_null());
        fs::remove_dir_all(root).unwrap();
    }
}
