use crate::{
    capacity::{Limits, configured},
    control::now,
    fleet::{Key, Window},
    slots::Slots,
};
use rusqlite::{Connection, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::path::Path;

const SCHEMA:&str="
CREATE TABLE IF NOT EXISTS device_capacity(device TEXT PRIMARY KEY,at INTEGER NOT NULL,cpu INTEGER,memory INTEGER,disk INTEGER,headroom INTEGER) STRICT;
CREATE TABLE IF NOT EXISTS worker_seats(project TEXT NOT NULL,session TEXT PRIMARY KEY,actor TEXT NOT NULL,device TEXT NOT NULL,slot INTEGER NOT NULL,expires INTEGER NOT NULL,task INTEGER,UNIQUE(project,actor),UNIQUE(project,task)) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS assigned_device ON worker_seats(device) WHERE task IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS assigned_slot ON worker_seats(slot) WHERE task IS NOT NULL;";
pub(crate) fn error(_: rusqlite::Error) -> String {
    "worker registry unavailable".into()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Sample {
    device: String,
    name: String,
    at: u64,
    cpu_percent: Option<u64>,
    memory_mib: Option<u64>,
    disk_mib: Option<u64>,
    commit_mib: Option<u64>,
}

pub fn record(path: &Path, input: &[u8]) -> Result<Value, String> {
    let s: Sample = serde_json::from_slice(input).map_err(|_| "invalid capacity")?;
    if !fresh(now(), Some(s.at), 90) || s.cpu_percent.is_some_and(|v| v > 100) {
        return Err("invalid capacity".into());
    }
    let mut db = Slots::open(path)?.db;
    let tx = db
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .map_err(error)?;
    tx.execute_batch(SCHEMA).map_err(error)?;
    let n=tx.execute("INSERT INTO device_capacity SELECT device,?3,?4,?5,?6,?7 FROM account_devices WHERE device=?1 AND name=?2
    ON CONFLICT(device) DO UPDATE SET at=excluded.at,cpu=excluded.cpu,memory=excluded.memory,disk=excluded.disk,headroom=excluded.headroom WHERE excluded.at>device_capacity.at",
    params![s.device,s.name,s.at,s.cpu_percent,s.memory_mib,s.disk_mib,s.commit_mib]).map_err(error)?;
    if n != 1 {
        return Err("unknown device or stale sample".into());
    }
    tx.commit().map_err(error)?;
    Ok(json!({"recorded":true}))
}
fn fresh(now: u64, at: Option<u64>, ttl: u64) -> bool {
    at.and_then(|at| now.checked_sub(at))
        .is_some_and(|age| age <= ttl)
}

pub fn enabled(path: &Path) -> bool {
    path.is_absolute()
        && Slots::open_read(path).is_ok_and(|s| {
            s.db.prepare("SELECT 1 FROM worker_seats,device_capacity LIMIT 0")
                .is_ok()
        })
}

#[derive(Serialize)]
pub(crate) struct Candidate {
    pub device: String,
    name: String,
    pub account: Option<Key>,
    #[serde(skip)]
    pub slot: Option<i64>,
    driver: Option<String>,
    login: String,
    login_at: u64,
    capacity_at: Option<u64>,
    cpu_percent: Option<u64>,
    memory_mib: Option<u64>,
    disk_mib: Option<u64>,
    commit_mib: Option<u64>,
    quota_at: Option<u64>,
    remaining_percent: Option<u64>,
    next_reset: Option<u64>,
    pub reasons: Vec<&'static str>,
    pub score: u64,
}

fn remaining(driver: &str, raw: &str, now: u64) -> Option<(u64, u64)> {
    let windows: Vec<Window> = serde_json::from_str(raw).ok()?;
    let mut minimum = None;
    let mut next = u64::MAX;
    for w in windows {
        let applies = match driver {
            "agy" => w.pool == "Gemini Models",
            "codex" | "claude" => matches!(w.pool.as_str(), "*" | "all"),
            _ => false,
        };
        if !applies {
            continue;
        }
        let value = w.remaining?;
        if !(0.0..=1.0).contains(&value) {
            return None;
        }
        if driver == "agy" && w.name == "5h" && w.reset.is_none() && value == 1.0 {
            continue;
        }
        if w.reset? <= now {
            return None;
        }
        next = next.min(w.reset?);
        minimum = Some(minimum.unwrap_or(100u64).min((value * 100.).floor() as u64));
    }
    minimum.map(|v| (v, next))
}

pub(crate) fn candidates(
    db: &Connection,
    now: u64,
    own: Option<&str>,
) -> Result<Vec<Candidate>, String> {
    let limits = Limits::read()?;
    let reserve = configured("CREW_WORKER_RESERVE_PERCENT", 20)?;
    if reserve > 100 {
        return Err("invalid worker reserve".into());
    }
    let mut sql=String::from("SELECT DISTINCT d.device,d.name,d.os,d.offline,b.driver,b.state,b.checked,s.provider,s.number,o.slot,
    c.at,c.cpu,c.memory,c.disk,c.headroom,q.at,q.windows,
    EXISTS(SELECT 1 FROM worker_seats w WHERE w.task IS NOT NULL AND (w.device=d.device OR w.slot=s.seq) AND w.session IS NOT ?1),
    ");
    for (table, expr) in [
        (
            "fleet",
            "EXISTS(SELECT 1 FROM fleet WHERE slot=s.seq AND busy_until>?2)",
        ),
        (
            "peer_outbox",
            "EXISTS(SELECT 1 FROM peer_outbox WHERE peer=d.peer AND state IN ('queued','running'))",
        ),
    ] {
        if db
            .prepare(&format!("SELECT 1 FROM {table} LIMIT 0"))
            .is_ok()
        {
            sql.push_str(expr)
        } else {
            sql.push('0')
        }
        sql.push(',');
    }
    sql.push_str("?2 FROM account_devices d LEFT JOIN account_bindings b ON d.device=b.device
    LEFT JOIN slots s ON b.slot=s.seq LEFT JOIN observed_logins o ON o.slot=s.seq
    LEFT JOIN device_capacity c ON c.device=d.device LEFT JOIN quota_samples q ON q.slot=s.seq AND q.at=(SELECT MAX(at) FROM quota_samples WHERE slot=s.seq)
    ORDER BY d.device,s.provider,s.number");
    let mut stmt = db.prepare(&sql).map_err(error)?;
    let mut rows = stmt.query(params![own, now]).map_err(error)?;
    let mut out = vec![];
    while let Some(r) = rows.next().map_err(error)? {
        let mut c = (|| -> rusqlite::Result<Candidate> {
            let driver: Option<String> = r.get(4)?;
            let quota = remaining(
                driver.as_deref().unwrap_or_default(),
                &r.get::<_, Option<String>>(16)?.unwrap_or_default(),
                now,
            );
            Ok(Candidate {
                driver,
                device: r.get(0)?,
                name: r.get(1)?,
                login: r.get::<_, Option<String>>(5)?.unwrap_or_default(),
                login_at: r.get::<_, Option<u64>>(6)?.unwrap_or_default(),
                account: match r.get::<_, Option<String>>(7)? {
                    Some(provider) => Some(Key {
                        provider,
                        number: r.get(8)?,
                    }),
                    None => None,
                },
                slot: r.get(9)?,
                capacity_at: r.get(10)?,
                cpu_percent: r.get(11)?,
                memory_mib: r.get(12)?,
                disk_mib: r.get(13)?,
                commit_mib: r.get(14)?,
                quota_at: r.get(15)?,
                remaining_percent: quota.map(|q| q.0),
                next_reset: quota.map(|q| q.1),
                reasons: vec![],
                score: 0,
            })
        })()
        .map_err(error)?;
        let reasons = &mut c.reasons;
        if r.get::<_, bool>(3).map_err(error)? {
            reasons.push("offline")
        }
        if c.login != "in" || c.slot.is_none() || !fresh(now, Some(c.login_at), 1200) {
            reasons.push("login_unconfirmed")
        }
        if !fresh(now, c.capacity_at, 180) {
            reasons.push("capacity_stale")
        }
        if c.cpu_percent.is_none_or(|v| v >= limits.cpu) {
            reasons.push("cpu")
        }
        if c.memory_mib.is_none_or(|v| v < limits.memory / 1048576) {
            reasons.push("memory")
        }
        if c.disk_mib.is_none_or(|v| v < limits.disk / 1048576) {
            reasons.push("disk")
        }
        if r.get::<_, String>(2).map_err(error)? == "windows"
            && c.commit_mib.is_none_or(|v| v < limits.memory / 1048576)
        {
            reasons.push("commit")
        }
        if !fresh(now, c.quota_at, 1200) || c.remaining_percent.is_none() {
            c.remaining_percent = None;
            c.next_reset = None;
            reasons.push("quota_unknown")
        } else if c.remaining_percent.unwrap_or(0) <= reserve {
            reasons.push("reserve")
        }
        if r.get::<_, bool>(17).map_err(error)?
            || r.get::<_, bool>(18).map_err(error)?
            || r.get::<_, bool>(19).map_err(error)?
        {
            reasons.push("busy")
        }
        if reasons.is_empty() {
            c.score =
                2 * c.remaining_percent.unwrap_or_default() + 100 - c.cpu_percent.unwrap_or(100)
        }
        out.push(c)
    }
    out.sort_by_key(|c| std::cmp::Reverse(c.score));
    Ok(out)
}

pub fn pool(path: &Path, desk: &Path, device: Option<&str>) -> Result<Value, String> {
    let db = Slots::open_read(path)?.db;
    let at = now();
    let mut rows = candidates(&db, at, None)?;
    if let Some(id) = device {
        rows.retain(|p| p.device == id);
        if rows.is_empty() {
            return Err("unknown device".into());
        }
    }
    let mut ready = vec![];
    if desk.is_file() && !desk.is_symlink() {
        let journal = Connection::open_with_flags(desk, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
            .map_err(error)?;
        let project: String = journal
            .query_row("SELECT opaque_id FROM desk_identity WHERE id=1", [], |r| {
                r.get(0)
            })
            .map_err(error)?;
        let mut stmt=db.prepare("SELECT actor,device,slot,expires FROM worker_seats WHERE project=?1 AND task IS NULL AND expires>?2 ORDER BY actor").map_err(error)?;
        let mut workers = stmt.query(params![project, at]).map_err(error)?;
        while let Some(w) = workers.next().map_err(error)? {
            let device: String = w.get(1).map_err(error)?;
            let slot: i64 = w.get(2).map_err(error)?;
            if let Some(p) = rows
                .iter()
                .find(|p| p.device == device && p.slot == Some(slot) && p.reasons.is_empty())
            {
                ready.push(json!({"actor":w.get::<_,String>(0).map_err(error)?,"device":device,"account":p.account,"expires":w.get::<_,u64>(3).map_err(error)?}));
            }
        }
    }
    let mut excluded = std::collections::BTreeMap::new();
    for row in &rows {
        let reasons = excluded
            .entry(&row.device)
            .or_insert_with(std::collections::BTreeMap::new);
        for reason in &row.reasons {
            *reasons.entry(reason).or_insert(0usize) += 1;
        }
    }
    let pairs: Vec<_> = rows
        .iter()
        .filter(|c| device.is_some() || c.reasons.is_empty())
        .collect();
    Ok(
        json!({"at":at,"eligible_pairs":rows.iter().filter(|c|c.reasons.is_empty()).count(),"pairs":pairs,"ready":ready,"exclusions_by_device":excluded}),
    )
}
