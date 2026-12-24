//! One provider snapshot per local account alias. No prompts, user handles or credentials.
use crate::{catalog::Catalog, journal::Journal};
use rusqlite::{Connection, TransactionBehavior, params};
use serde_json::{Value, json};
use std::{
    path::Path,
    time::{SystemTime, UNIX_EPOCH},
};

const MAX_AGE: u64 = 600;
fn msg(e: impl std::fmt::Display) -> String {
    e.to_string()
}
fn clock() -> Result<u64, String> {
    Ok(SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(msg)?
        .as_secs())
}
pub(crate) fn setup(db: &Connection) -> Result<(), String> {
    db.execute_batch(
        "CREATE TABLE IF NOT EXISTS agy_catalog (
 account TEXT PRIMARY KEY, generation INTEGER NOT NULL, observed INTEGER,
 healthy INTEGER NOT NULL DEFAULT 0, snapshot TEXT, change TEXT
 )",
    )
    .map_err(msg)
}
pub fn valid_alias(s: &str) -> bool {
    s.starts_with(|c: char| c.is_ascii_alphanumeric())
        && s.len() <= 128
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
}
#[derive(Debug, Clone)]
pub struct Binding {
    account: String,
    model: String,
}
impl Binding {
    pub fn new(account: String, model: String) -> Result<Self, String> {
        if !valid_alias(&account) || !valid_alias(&model) {
            return Err("use an account alias and exact model ID".into());
        }
        Ok(Self { account, model })
    }
    pub(crate) fn check(&self, db: &Connection, now: u64) -> Result<Value, String> {
        let item = one(db, &self.account, now)?;
        if item["health"] != "fresh" {
            return Err("Antigravity account needs refresh".into());
        }
        let found = item["models"]
            .as_array()
            .and_then(|a| a.iter().find(|m| m["id"] == self.model))
            .ok_or("model no longer listed by Antigravity")?;
        if found["state"] != "available" {
            return Err("Antigravity quota exhausted or unknown".into());
        }
        Ok(
            json!({"provider":"antigravity","account":self.account,"model":self.model,"pool":found["pool"],"observed_at":item["observed_at"]}),
        )
    }
}

fn decode(raw: Option<String>) -> Result<Option<Catalog>, String> {
    raw.map(|s| serde_json::from_str(&s).map_err(msg))
        .transpose()
}

pub fn refresh(
    path: &Path,
    account: &str,
    collect: impl FnOnce() -> Result<(String, String), String>,
) -> Result<Value, String> {
    if !valid_alias(account) {
        return Err("invalid account alias".into());
    }
    let mut j = Journal::open(path, "collector", "owner", 300)?;
    let db = &mut j.db;
    let generation: i64 = db
        .query_row(
            "INSERT INTO agy_catalog(account,generation) VALUES(?1,1)
 ON CONFLICT(account) DO UPDATE SET generation=generation+1 RETURNING generation",
            [account],
            |r| r.get(0),
        )
        .map_err(msg)?;
    let started = clock()?;
    let result = collect().and_then(|(models, usage)| Catalog::parse(&models, &usage));
    let tx = db
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(msg)?;
    let (latest, raw, observed): (i64, Option<String>, Option<u64>) = tx
        .query_row(
            "SELECT generation,snapshot,observed FROM agy_catalog WHERE account=?1",
            [account],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .map_err(msg)?;
    if latest != generation {
        return Err("superseded by a newer refresh".into());
    }
    let now = clock()?;
    if result.is_err()
        || observed.is_some_and(|t| started < t)
        || now.checked_sub(started).is_none_or(|age| age >= MAX_AGE)
    {
        tx.execute(
            "UPDATE agy_catalog SET healthy=0 WHERE account=?1",
            [account],
        )
        .map_err(msg)?;
        tx.commit().map_err(msg)?;
        return Err(result
            .err()
            .unwrap_or_else(|| "invalid collection time".into()));
    }
    let catalog = result?;
    let previous = decode(raw)?.map(|c| c.ids()).unwrap_or_default();
    let ids = catalog.ids();
    let delta = json!({"added":ids.difference(&previous).collect::<Vec<_>>(),"removed":previous.difference(&ids).collect::<Vec<_>>(),"at":started});
    tx.execute(
        "UPDATE agy_catalog SET observed=?2,healthy=1,snapshot=?3,
 change=CASE WHEN ?4 THEN ?5 ELSE change END WHERE account=?1",
        params![
            account,
            started,
            serde_json::to_string(&catalog).map_err(msg)?,
            ids != previous,
            delta.to_string()
        ],
    )
    .map_err(msg)?;
    let out = one(&tx, account, now)?;
    tx.commit().map_err(msg)?;
    Ok(out)
}
fn one(db: &Connection, account: &str, now: u64) -> Result<Value, String> {
    let (healthy, observed, raw, delta): (bool, Option<u64>, Option<String>, Option<String>) = db
        .query_row(
            "SELECT healthy,observed,snapshot,change FROM agy_catalog WHERE account=?1",
            [account],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .map_err(|_| "Antigravity account not registered")?;
    let health = if !healthy {
        "unavailable"
    } else if observed
        .and_then(|at| now.checked_sub(at))
        .is_some_and(|age| age < MAX_AGE)
    {
        "fresh"
    } else {
        "stale"
    };
    let mut out = decode(raw)?
        .map(|c| c.view(now))
        .unwrap_or_else(|| json!({"models":[],"pools":[]}));
    if health != "fresh" {
        for k in ["models", "pools"] {
            if let Some(items) = out[k].as_array_mut() {
                for item in items {
                    item["state"] = json!("unknown");
                }
            }
        }
    }
    out["account"] = json!(account);
    out["health"] = json!(health);
    out["observed_at"] = json!(observed);
    out["expires_at"] = json!(observed.map(|at| at.saturating_add(MAX_AGE)));
    out["last_change"] = serde_json::from_str(delta.as_deref().unwrap_or("null")).map_err(msg)?;
    Ok(out)
}
pub(crate) fn list(
    db: &Connection,
    now: u64,
    account: Option<&str>,
    full: bool,
) -> Result<Value, String> {
    if let Some(alias) = account {
        return one(db, alias, now);
    }
    let mut q = db
        .prepare("SELECT account FROM agy_catalog ORDER BY account")
        .map_err(msg)?;
    let items = q
        .query_map([], |r| r.get::<_, String>(0))
        .map_err(msg)?
        .map(|r| {
            let row = one(db, &r.map_err(msg)?, now)?;
            if full {
                return Ok(row);
            }
            let models = row["models"].as_array().ok_or("invalid catalog")?;
            let available = models.iter().filter(|m| m["state"] == "available").count();
            Ok::<_, String>(json!({"account":row["account"],"health":row["health"],
                "observed_at":row["observed_at"],"last_change_at":row["last_change"]["at"],
                "listed":models.len(),"available":available}))
        })
        .collect::<Result<Vec<_>, _>>()?;
    Ok(json!({"provider":"antigravity","accounts":items}))
}
