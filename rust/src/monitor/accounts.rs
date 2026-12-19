use super::{ERROR, ledger, now};
use crate::{
    devices,
    fleet::{Fleet, Window},
    slots::Slots,
};
use rusqlite::{Error::InvalidQuery, OptionalExtension, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{collections::HashSet, path::Path};

const TTL: u64 = 1200;
const SCHEMA:&str="
CREATE TABLE IF NOT EXISTS account_devices(
 device TEXT PRIMARY KEY, name TEXT NOT NULL, os TEXT NOT NULL, peer TEXT UNIQUE,
 checked INTEGER NOT NULL, success INTEGER, offline INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS account_bindings(
 device TEXT NOT NULL REFERENCES account_devices(device), driver TEXT NOT NULL, profile TEXT NOT NULL,
 slot INTEGER REFERENCES slots(seq), state TEXT NOT NULL, checked INTEGER NOT NULL,
 PRIMARY KEY(device,driver,profile)
) STRICT;
CREATE INDEX IF NOT EXISTS bindings_by_slot ON account_bindings(slot);";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Binding {
    driver: String,
    profile: String,
    state: String,
    identity: Option<String>,
    windows: Vec<Window>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Batch {
    device: String,
    name: String,
    os: String,
    peer: Option<String>,
    at: u64,
    #[serde(default)]
    offline: bool,
    rows: Vec<Binding>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Sample {
    device: String,
    identity: String,
    at: u64,
    windows: Vec<Window>,
}

fn id(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 96
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}
fn hex(s: &str) -> bool {
    s.bytes()
        .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}
fn recent(t: u64, at: u64, ttl: u64) -> bool {
    t.checked_sub(at).is_some_and(|age| age <= ttl)
}
fn valid(windows: &[Window]) -> bool {
    let mut seen = HashSet::new();
    windows.len() <= 32
        && windows.iter().all(|w| {
            id(&w.name)
                && (w.pool == "*" || crate::slots::display_name(&w.pool).is_ok())
                && seen.insert((&w.pool, &w.name))
                && w.remaining.is_some_and(|r| (0.0..=1.0).contains(&r))
                && w.reset.is_none_or(|r| r > 0 && r < 253402300800)
        })
}

impl Batch {
    fn valid(&self) -> bool {
        let mut seen = HashSet::new();
        id(&self.device)
            && crate::slots::display_name(&self.name).is_ok()
            && recent(now(), self.at, 300)
            && self
                .peer
                .as_ref()
                .is_none_or(|p| matches!(p.len(), 32 | 64) && hex(p))
            && self.offline == self.rows.is_empty()
            && self.rows.len() <= 64
            && (if self.offline {
                self.os == "unknown"
            } else {
                matches!(self.os.as_str(), "macos" | "windows" | "linux")
            })
            && self.rows.iter().all(|r| {
                devices::name(&r.driver).is_ok()
                    && id(&r.profile)
                    && seen.insert((&r.driver, &r.profile))
                    && valid(&r.windows)
                    && match r.state.as_str() {
                        "in" => r.identity.as_ref().is_some_and(|v| v.len() == 64 && hex(v)),
                        "out" | "unavailable" | "unknown" => {
                            r.identity.is_none() && r.windows.is_empty()
                        }
                        _ => false,
                    }
            })
    }
}
pub fn ingest(path: &Path, b: Batch) -> Result<Value, String> {
    if !b.valid() {
        return Err("invalid device observation".into());
    }
    Fleet::open(path)?;
    ledger::write(path, |tx| {
        tx.execute_batch(SCHEMA)?;
        let prior = tx
            .query_row(
                "SELECT name,checked,peer FROM account_devices WHERE device=?1",
                [&b.device],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, u64>(1)?,
                        r.get::<_, Option<String>>(2)?,
                    ))
                },
            )
            .optional()?;
        if let Some((name, at, peer)) = prior {
            if !name.eq_ignore_ascii_case(&b.name) || peer.is_some() && peer != b.peer {
                return Err(InvalidQuery);
            }
            if at >= b.at {
                return Ok(json!({"updated":false,"reason":"old_or_duplicate"}));
            }
        }
        tx.execute(
            "INSERT INTO account_devices(device,name,os,peer,checked,success,offline)
 VALUES(?1,?2,?3,?4,?5,?6,?7) ON CONFLICT(device) DO UPDATE SET checked=excluded.checked,
 success=coalesce(excluded.success,success),offline=excluded.offline,
 os=CASE WHEN excluded.offline THEN os ELSE excluded.os END,peer=coalesce(peer,excluded.peer)",
            params![
                b.device,
                b.name,
                b.os,
                b.peer,
                b.at,
                (!b.offline).then_some(b.at),
                b.offline
            ],
        )?;
        if b.offline {
            return Ok(json!({"updated":true,"offline":true}));
        }
        tx.execute(
            "UPDATE account_bindings SET state='missing' WHERE device=?1",
            [&b.device],
        )?;
        let mut samples = Vec::new();
        for row in &b.rows {
            let slot = if let Some(identity) = &row.identity {
                let key = ledger::resolve_in(
                    tx,
                    &row.driver,
                    devices::name(&row.driver).map_err(|_| InvalidQuery)?,
                    identity,
                    true,
                )?;
                samples.push(json!({"slot":key,"signed_in":true,"windows":row.windows}));
                Some(tx.query_row(
                    "SELECT slot FROM observed_logins WHERE identity=?1",
                    [identity],
                    |r| r.get::<_, i64>(0),
                )?)
            } else {
                None
            };
            tx.execute("INSERT INTO account_bindings(device,driver,profile,slot,state,checked) VALUES(?1,?2,?3,?4,?5,?6)
 ON CONFLICT(device,driver,profile) DO UPDATE SET slot=coalesce(excluded.slot,slot),state=excluded.state,checked=excluded.checked",
 params![b.device,row.driver,row.profile,slot,row.state,b.at])?;
        }
        ledger::record_in(tx, b.at, &samples)?;
        Ok(json!({"updated":true,"bindings":b.rows.len(),"verified":samples.len()}))
    })
}

pub fn sample(path: &Path, s: Sample) -> Result<Value, String> {
    if !id(&s.device)
        || !recent(now(), s.at, 300)
        || s.identity.len() != 64
        || !hex(&s.identity)
        || s.windows.is_empty()
        || !valid(&s.windows)
    {
        return Err("invalid usage observation".into());
    }
    ledger::write(path, |tx| {
        let key = tx.query_row(
            "SELECT s.provider,s.number FROM slots s JOIN observed_logins o ON o.slot=s.seq
 JOIN account_bindings b ON s.seq=b.slot JOIN account_devices d ON d.device=b.device
 WHERE b.device=?1 AND o.identity=?2 AND b.state='in' AND d.offline=0 AND b.driver='claude'
 AND b.checked BETWEEN ?3 AND ?4 LIMIT 1",
            params![s.device, s.identity, s.at.saturating_sub(TTL), s.at],
            |r| Ok(json!({"provider":r.get::<_,String>(0)?,"number":r.get::<_,u64>(1)?})),
        )?;
        ledger::record_in(
            tx,
            s.at,
            &[json!({"signed_in":true,"slot":key,"windows":s.windows})],
        )?;
        Ok(json!({"slot":key,"at":s.at}))
    })
}

pub fn read(path: &Path) -> Result<Value, String> {
    let slots = Slots::open_read(path)?;
    let db = &slots.db;
    let tx = db.unchecked_transaction().map_err(|_| ERROR)?;
    let t = now();
    let result = load(&tx, t).map_err(|_| ERROR)?;
    tx.commit().map_err(|_| ERROR)?;
    Ok(result)
}
fn load(db: &rusqlite::Connection, t: u64) -> rusqlite::Result<Value> {
    let mut devices = vec![];
    let mut accounts = vec![];
    let mut q = db.prepare(
        "SELECT device,name,os,checked,success,offline,peer FROM account_devices ORDER BY name",
    )?;
    let mut links=db.prepare("SELECT b.driver,b.state,b.checked,s.provider,s.number FROM account_bindings b LEFT JOIN slots s ON s.seq=b.slot WHERE device=?1 ORDER BY b.driver,s.number")?;
    let guardians = db.table_exists(None, "guardian_routes")?;
    for row in q.query_map([], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, String>(2)?,
            r.get::<_, u64>(3)?,
            r.get::<_, Option<u64>>(4)?,
            r.get::<_, bool>(5)?,
            r.get::<_, Option<String>>(6)?,
        ))
    })? {
        let (device, name, os, checked, last, offline, peer) = row?;
        let fresh = !offline && recent(t, checked, TTL);
        let mut bindings = Vec::new();
        for x in links.query_map([device], |r| {
            let recorded = r.get::<_, String>(1)?;
            let state = if fresh { recorded.as_str() } else { "unknown" };
            let key = r
                .get::<_, Option<u64>>(4)?
                .map(|n| json!({"provider":r.get::<_,String>(3).ok(),"number":n}));
            let mut entry =
                json!({"driver":r.get::<_,String>(0)?,"state":state,"at":r.get::<_,u64>(2)?});
            if let Some(key) = key {
                entry[if state == "in" { "slot" } else { "last_slot" }] = key
            }
            Ok(entry)
        })? {
            let entry = x?;
            if !bindings.contains(&entry) {
                bindings.push(entry)
            }
        }
        if guardians && let Some(p) = peer {
            let mut g =
                db.prepare("SELECT runtime,provider,slot,at FROM guardian_routes WHERE peer=?1")?;
            for route in g.query_map([p], |r| {
                let at = r.get::<_, u64>(3)?;
                let mut v = json!({"driver":r.get::<_,String>(0)?,"at":at});
                let key = json!({"provider":r.get::<_,String>(1)?,"number":r.get::<_,u64>(2)?});
                if recent(t, at, TTL) {
                    v["state"] = json!("reported");
                    v["slot"] = key
                } else {
                    v["state"] = json!("unknown");
                    v["last_slot"] = key
                }
                Ok(v)
            })? {
                bindings.push(route?)
            }
        }
        devices.push(json!({"name":name,"os":os,"checked":checked,"last_success":last,"state":if offline{"offline"}else if fresh{"observed"}else{"stale"},"bindings":bindings}));
    }
    let mut q=db.prepare("SELECT s.provider,s.number,o.slot,q.at,q.windows FROM slots s
 LEFT JOIN observed_logins o ON s.seq=o.slot
 LEFT JOIN quota_samples q ON q.slot=s.seq AND q.at=(SELECT max(at) FROM quota_samples WHERE slot=s.seq) ORDER BY s.seq")?;
    for item in q.query_map([],|r|{
 let at=r.get::<_,Option<u64>>(3)?;
 let raw=r.get::<_,Option<String>>(4)?;
 let windows:Vec<Window>=serde_json::from_str(raw.as_deref().unwrap_or("[]")).map_err(|_|InvalidQuery)?;
 let windows=windows.into_iter().map(|w|{
 let current=at.is_some_and(|a|recent(t,a,TTL))&&w.reset.is_some_and(|reset|reset>t);
 json!({"pool":w.pool,"name":w.name,"reset":w.reset,"remaining":if current{w.remaining}else{None},"last_remaining":w.remaining,"current":current})
 }).collect::<Vec<_>>();
 Ok(json!({"provider":r.get::<_,String>(0)?,"number":r.get::<_,u64>(1)?,"identified":r.get::<_,Option<i64>>(2)?.is_some(),"at":at,"windows":windows}))
 })?{accounts.push(item?)}
    Ok(json!({"at":t,"observe_only":true,"accounts":accounts,"devices":devices}))
}
