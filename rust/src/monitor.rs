use crate::{
    control::now,
    devices,
    pairing::{self, Pairing},
};
use rusqlite::{Connection, OpenFlags, params};
use serde_json::{Value, json};
use std::{path::Path, thread, time::Duration};

const ERROR: &str = "monitor storage unavailable";
pub mod accounts;
mod exceptions;
pub mod guardian;
pub use exceptions::observe;
mod ledger;
pub use ledger::{archive, history};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missing_evidence_never_means_available() {
        for row in [
            json!({}),
            json!({"signed_in":true,"windows":[]}),
            json!({"signed_in":true,"windows":[{"remaining":null}]}),
            json!({"signed_in":true,"windows":[{"remaining":0,"reset":100}]}),
        ] {
            assert_eq!(usage(&row, 100), "unknown");
        }
    }

    #[test]
    fn distinct_pool_and_identity_states() {
        let mut row =
            json!({"signed_in":true,"windows":[{"remaining":0.2},{"remaining":0.0,"reset":101}]});
        assert_eq!(usage(&row, 100), "limited");
        row["windows"][1]["remaining"] = json!(0.8);
        assert_eq!(usage(&row, 100), "remaining");
        row["changed"] = json!(true);
        assert_eq!(usage(&row, 100), "remaining");
    }

    #[test]
    fn rotated_login_is_observe_only_and_stable() {
        let root = std::env::temp_dir().join(format!("pc-rotate-{}-{}", std::process::id(), now()));
        std::fs::create_dir(&root).unwrap();
        let path = root.join("slots.db");
        crate::fleet::Fleet::open(&path).unwrap();
        crate::slots::Slots::open(&path)
            .unwrap()
            .register("AGY", None, "first")
            .unwrap();
        for register in [true, false, true] {
            let mut row = json!({"driver":"agy","signed_in":true,"changed":true,"local_identity":"a".repeat(64),"slot":{"provider":"AGY","number":1}});
            separate_login(&path, &mut row, register).unwrap();
            assert_eq!(row["slot"]["number"], 2);
            assert_eq!(row["pinned_slot"]["number"], 1);
            assert!(row["observe_only"] == true && row.get("local_identity").is_none());
        }
        assert_eq!(crate::slots::Slots::read(&path).unwrap().len(), 2);
        assert!(crate::fleet::Fleet::read(&path, now()).unwrap().is_empty());
        std::fs::remove_file(path).unwrap();
        std::fs::remove_dir(root).unwrap();
    }

    #[test]
    fn stopped_owner_cannot_claim_online() {
        let root = std::env::temp_dir().join(format!("pc-expiry-{}-{}", std::process::id(), now()));
        std::fs::create_dir(&root).unwrap();
        let path = root.join("slots.db");
        assert!(read(&path)["stale"] == true);
        store(
            &path,
            "peers",
            &json!([{"online":true,"observation":{"stale":false}}]),
        )
        .unwrap();
        assert!(read(&path)["peers"][0]["online"] == true);
        let file = path.with_extension("monitor.sqlite");
        Connection::open(&file)
            .unwrap()
            .execute("UPDATE snapshots SET at=0", [])
            .unwrap();
        let state = read(&path);
        assert!(state["peers"][0]["online"] == false);
        assert!(state["peers"][0]["observation"]["stale"] == true);
        std::fs::remove_file(file).unwrap();
        std::fs::remove_dir(root).unwrap();
    }
}

pub(crate) fn store(path: &Path, name: &str, data: &Value) -> Result<(), String> {
    let target = path.with_extension("monitor.sqlite");
    if target.is_symlink() || target == path {
        return Err(ERROR.into());
    }
    let db = Connection::open(target).map_err(|_| ERROR)?;
    db.execute_batch("CREATE TABLE IF NOT EXISTS snapshots(name TEXT PRIMARY KEY, at INTEGER NOT NULL, body TEXT NOT NULL)").map_err(|_|ERROR)?;
    db.execute("INSERT INTO snapshots VALUES(?1,?2,?3) ON CONFLICT(name) DO UPDATE SET at=excluded.at,body=excluded.body",
        params![name,now(),data.to_string()]).map_err(|_| ERROR)?;
    Ok(())
}

fn fetch(db: &Connection, name: &str, ttl: u64) -> Option<(Value, bool)> {
    let (at, raw): (u64, String) = db
        .query_row("SELECT at,body FROM snapshots WHERE name=?1", [name], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })
        .ok()?;
    let age = now().checked_sub(at);
    Some((
        serde_json::from_str(&raw).ok()?,
        age.is_none_or(|s| s > ttl),
    ))
}

fn usage(row: &Value, at: u64) -> &'static str {
    if row["signed_in"] != true {
        return "unknown";
    }
    let Some(windows) = row["windows"].as_array().filter(|v| !v.is_empty()) else {
        return "unknown";
    };
    let mut complete = true;
    for window in windows {
        if window["reset"].as_u64().is_some_and(|reset| reset <= at) {
            complete = false;
            continue;
        }
        match window["remaining"].as_f64() {
            Some(0.0) => return "limited",
            Some(r) if r > 0. && r <= 1. => (),
            _ => complete = false,
        }
    }
    if complete { "remaining" } else { "unknown" }
}

pub fn read(path: &Path) -> Value {
    let mut out = json!({"peers":[],"stale":true,"accounts":[],"accounts_stale":true});
    let file = path.with_extension("monitor.sqlite");
    if file.is_symlink() {
        return out;
    }
    let Ok(db) = Connection::open_with_flags(file, OpenFlags::SQLITE_OPEN_READ_ONLY) else {
        return out;
    };
    if let Some((mut peers, stale)) = fetch(&db, "peers", 45) {
        if stale && let Some(rows) = peers.as_array_mut() {
            for peer in rows {
                peer["online"] = json!(false);
                if peer["observation"].is_object() {
                    peer["observation"]["stale"] = json!(true);
                }
            }
        }
        out["peers"] = peers;
        out["stale"] = json!(stale);
    }
    if let Some((mut local, stale)) = fetch(&db, "local", 150)
        && local.is_object()
    {
        local["stale"] = json!(stale);
        out["local"] = local;
    }
    if let Some((mut data, stale)) = fetch(&db, "accounts", 600) {
        out["accounts_at"] = data["at"].take();
        out["device"] = data["device"].take();
        out["accounts_stale"] = json!(stale);
        if let Some(rows) = data["accounts"].as_array_mut() {
            for row in rows {
                row["usage"] = json!(if stale { "unknown" } else { usage(row, now()) });
            }
            out["accounts"] = data["accounts"].take();
        }
    }
    out
}

pub fn summary(path: &Path) -> Value {
    exceptions::observe(path, &json!({})).unwrap_or_else(|_| read(path))
}

fn snapshot(path: &Path) -> Value {
    let mut state = read(path);
    state["guardian_routes"] = guardian::routes(path);
    state
}

fn slim_summary(mut state: Value) -> Value {
    fn slim(sample: &mut Value) {
        if let Some(rows) = sample["sessions"].as_array_mut() {
            let before = rows.len();
            rows.retain(|row| row["state"] != "history");
            let count = rows.len();
            rows.truncate(32);
            sample["history_count"] = json!(before - count);
            sample["more"] = json!(count.saturating_sub(32));
        }
    }
    if state["local"].is_object() {
        slim(&mut state["local"]);
    }
    if let Some(rows) = state["peers"].as_array_mut() {
        for peer in rows {
            if let Some(mut device) = peer.as_object_mut().unwrap().remove("device")
                && device["capacity"].is_object()
            {
                let stale = peer["online"] != true
                    || peer["updated"]
                        .as_u64()
                        .and_then(|stamp| now().checked_sub(stamp))
                        .is_none_or(|age| age > 150);
                let mut capacity = device["capacity"].take();
                capacity["stale"] = json!(stale);
                if stale {
                    capacity["allowed"] = json!(false);
                }
                peer["capacity"] = capacity;
            }
            if peer["observation"].is_object() {
                slim(&mut peer["observation"]);
            }
        }
    }
    state
}

fn separate_login(path: &Path, row: &mut Value, register: bool) -> Result<(), String> {
    let identity = row
        .as_object_mut()
        .ok_or(ERROR)?
        .remove("local_identity")
        .unwrap_or_default();
    if row["signed_in"] != true {
        return Ok(());
    }
    let Some(id) = identity
        .as_str()
        .filter(|s| s.len() == 64 && s.bytes().all(|c| c.is_ascii_hexdigit()))
    else {
        row["windows"] = json!([]);
        return Ok(());
    };
    let resolved = ledger::resolve(path, row["driver"].as_str().ok_or(ERROR)?, id, register)?;
    if row["slot"] != resolved || row["changed"] == true {
        let pinned = row["slot"].take();
        if !pinned.is_null() {
            row["pinned_slot"] = pinned;
        }
        row["observe_only"] = json!(true);
        row["slot"] = resolved;
    }
    Ok(())
}

pub fn collect(path: &Path, register: bool) -> Result<Value, String> {
    let previous = read(path);
    if let (Some(rows), Some(at)) = (
        previous["accounts"].as_array(),
        previous["accounts_at"].as_u64(),
    ) {
        ledger::record(path, at, rows)?;
    }
    let mut view = devices::monitor_local(path)?;
    let rows = view["providers"]
        .as_array_mut()
        .ok_or("missing providers")?;
    for row in rows.iter_mut() {
        separate_login(path, row, register)?;
        row.as_object_mut().unwrap().remove("account");
        row.as_object_mut().unwrap().remove("profile");
        row["usage"] = json!(usage(row, now()));
    }
    carry_history(rows, &previous);
    let data = json!({"accounts":view["providers"],"at":view["at"],"device":view["name"]});
    ledger::record(
        path,
        data["at"].as_u64().ok_or(ERROR)?,
        data["accounts"].as_array().ok_or(ERROR)?,
    )?;
    store(path, "accounts", &data)?;
    Ok(data)
}

fn carry_history(rows: &mut [Value], previous: &Value) {
    for row in rows
        .iter_mut()
        .filter(|row| row["usage"] == "unknown" && row["slot"].is_object())
    {
        let prior = previous["accounts"]
            .as_array()
            .into_iter()
            .flatten()
            .find(|old| {
                old["driver"] == row["driver"]
                    && (old["slot"] == row["slot"]
                        || (row["signed_in"].is_null() && old["pinned_slot"] == row["slot"]))
            });
        if let Some(old) = prior {
            if old["signed_in"] == true
                && old["windows"]
                    .as_array()
                    .is_some_and(|windows| !windows.is_empty())
            {
                row["last_confirmed"] = json!({"at":previous["accounts_at"],"slot":old["slot"],"windows":old["windows"]});
            } else if old["last_confirmed"].is_object()
                && (row["signed_in"].is_null() || old["last_confirmed"]["slot"] == row["slot"])
            {
                row["last_confirmed"] = old["last_confirmed"].clone();
            } else if old["signed_in"] == true && row["signed_in"].is_null() {
                row["last_confirmed"] = json!({"at":previous["accounts_at"],"slot":old["slot"]});
            }
        }
    }
}

#[cfg(test)]
#[test]
fn history_is_not_current_quota_or_a_different_login() {
    let previous = json!({"accounts_at":7,"accounts":[{"driver":"agy","slot":{"number":2},"pinned_slot":{"number":1},"signed_in":true,"windows":[{"remaining":0.3}]}]});
    let mut rows = vec![
        json!({"driver":"agy","slot":{"number":2},"signed_in":true,"usage":"unknown","windows":[]}),
        json!({"driver":"agy","slot":{"number":1},"signed_in":true,"usage":"unknown","windows":[]}),
    ];
    carry_history(&mut rows, &previous);
    assert_eq!(rows[0]["last_confirmed"]["at"], 7);
    assert_eq!(usage(&rows[0], 9), "unknown");
    assert!(rows[1].get("last_confirmed").is_none());
}

pub fn watch(path: &Path) -> Result<(), String> {
    run_watcher(path, true)
}

fn run_watcher(path: &Path, automatic: bool) -> Result<(), String> {
    crate::fleet::Fleet::open(path)?;
    let file = path.with_extension("monitor.lock");
    if file.is_symlink() {
        return Err(ERROR.into());
    }
    let guard = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(file)
        .map_err(|_| ERROR)?;
    fs2::FileExt::try_lock_exclusive(&guard).map_err(|_| "account monitor already running")?;
    let (tx, rx) = std::sync::mpsc::sync_channel(1);
    if automatic {
        let registry = path.to_owned();
        thread::Builder::new()
            .spawn(move || {
                let mut prior = std::collections::BTreeMap::new();
                loop {
                    for found in crate::provider::login_fingerprints() {
                        let Some(sample) = found.observation.filter(|s| s.signed_in) else {
                            continue;
                        };
                        let Some(id) = sample.identity else { continue };
                        let key = (found.driver.clone(), found.profile);
                        if prior.get(&key) == Some(&id) {
                            continue;
                        }
                        if ledger::resolve(&registry, &found.driver, &id, true).is_err() {
                            continue;
                        }
                        prior.insert(key, id);
                        if let Err(std::sync::mpsc::TrySendError::Disconnected(_)) = tx.try_send(())
                        {
                            return;
                        }
                    }
                    thread::sleep(Duration::from_secs(45));
                }
            })
            .map_err(|_| ERROR)?;
    }
    let mut changed = false;
    loop {
        let age = read(path)["accounts_at"]
            .as_u64()
            .and_then(|at| now().checked_sub(at));
        if (changed || age.is_none_or(|seconds| seconds >= 300))
            && let Err(e) = collect(path, automatic)
        {
            eprintln!("{e}")
        }
        if automatic {
            changed = rx.recv_timeout(Duration::from_secs(45)).is_ok();
        } else {
            thread::sleep(Duration::from_secs(60));
        }
    }
}

pub fn start(path: &Path, pair: &Pairing) -> Result<(), String> {
    let peers = pair.reader();
    let mut last = peers();
    store(path, "peers", &last)?;
    let registry = path.to_owned();
    thread::Builder::new()
        .spawn(move || {
            loop {
                let sample = pairing::local_observation();
                if !sample.is_null() {
                    let _ = store(&registry, "local", &sample);
                }
                thread::sleep(Duration::from_secs(60));
            }
        })
        .map_err(|_| ERROR)?;
    let registry = path.to_owned();
    thread::Builder::new()
        .spawn(move || {
            if let Err(e) = run_watcher(&registry, false) {
                eprintln!("{e}")
            }
        })
        .map_err(|_| ERROR)?;
    let registry = path.to_owned();
    thread::Builder::new()
        .spawn(move || {
            let mut written = std::time::Instant::now();
            loop {
                thread::sleep(Duration::from_secs(2));
                let mut next = peers();
                if next.is_null() {
                    break;
                }
                let body = next.clone();
                for row in next.as_array_mut().into_iter().flatten() {
                    if let Some(object) = row.as_object_mut() {
                        object.remove("last_seen");
                    }
                }
                if (next != last || written.elapsed() >= Duration::from_secs(24))
                    && store(&registry, "peers", &body).is_ok()
                {
                    last = next;
                    written = std::time::Instant::now();
                }
            }
        })
        .map_err(|_| ERROR)?;
    Ok(())
}
