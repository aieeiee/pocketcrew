use super::{Endpoint, Entry, Key, Observation, Request, Reservation, Window};
use crate::{
    resources::valid_alias,
    slots::{Slots, looks_private},
};
use rusqlite::{Connection, OptionalExtension, Row, Transaction, TransactionBehavior, params};
use std::{collections::HashSet, path::Path};

pub struct Fleet {
    slots: Slots,
}

const SCHEMA: &str = "
    CREATE TABLE IF NOT EXISTS fleet (
        slot INTEGER PRIMARY KEY REFERENCES slots(seq),
        driver TEXT NOT NULL,
        profile TEXT,
        host TEXT,
        observed_at INTEGER,
        observation TEXT,
        token TEXT UNIQUE,
        busy_until INTEGER,
        profile_lock INTEGER NOT NULL DEFAULT 0,
        valid_from INTEGER NOT NULL DEFAULT 0,
        CHECK ((observation IS NULL) = (observed_at IS NULL)),
        CHECK ((token IS NULL) = (busy_until IS NULL)),
        CHECK (profile_lock = 0 OR (profile_lock = 1 AND token IS NOT NULL))
    ) STRICT;
    CREATE UNIQUE INDEX IF NOT EXISTS fleet_endpoint ON fleet(
        driver, coalesce(profile, '') COLLATE NOCASE, coalesce(host, '') COLLATE NOCASE
    );";

fn db_error(_: rusqlite::Error) -> String {
    "Slot connections unavailable".into()
}

fn valid_name(name: &str) -> bool {
    valid_alias(name) && !name.contains("..") && !name.ends_with('.') && !looks_private(name)
}

fn device_name(name: &str) -> bool {
    let stem = name
        .split('.')
        .next()
        .unwrap_or_default()
        .to_ascii_uppercase();
    matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL")
        || matches!(
            stem.as_bytes(),
            [b'C', b'O', b'M', b'1'..=b'9'] | [b'L', b'P', b'T', b'1'..=b'9']
        )
}

pub fn validate_endpoint(endpoint: &Endpoint) -> Result<(), String> {
    if !matches!(
        endpoint.driver.as_str(),
        "codex" | "agy" | "claude" | "grok"
    ) {
        return Err("Unknown CLI driver".into());
    }
    if endpoint
        .profile
        .as_deref()
        .is_some_and(|s| !valid_name(s) || device_name(s))
        || endpoint.host.as_deref().is_some_and(|s| !valid_name(s))
    {
        return Err("Use public CLI profile and SSH aliases".into());
    }
    Ok(())
}

pub(crate) fn valid_model(id: &str) -> bool {
    id.len() <= 128 && id.split(['/', ':']).all(valid_name)
}

fn valid_identity(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

pub(crate) fn validate_observation(sample: &Observation) -> Result<(), String> {
    let mut models = HashSet::new();
    let public =
        |s: &str| !s.trim().is_empty() && !looks_private(s) && !s.chars().any(char::is_control);
    if sample.models.iter().any(|m| {
        !valid_model(&m.id)
            || !models.insert(&m.id)
            || m.pool.as_deref().is_some_and(|s| !public(s))
    }) || sample.windows.iter().any(|w| {
        !public(&w.pool)
            || !public(&w.name)
            || w.remaining.is_some_and(|v| !(0.0..=1.0).contains(&v))
    }) || looks_private(&sample.note)
        || sample
            .identity
            .as_deref()
            .is_some_and(|id| !valid_identity(id))
    {
        return Err("Invalid CLI observation".into());
    }
    Ok(())
}

fn provider_key(name: &str) -> String {
    name.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase()
}

fn slot(db: &Connection, key: &Key) -> Result<i64, String> {
    db.query_row(
        "SELECT seq FROM slots WHERE provider_key = ?1 AND number = ?2",
        params![provider_key(&key.provider), key.number],
        |r| r.get(0),
    )
    .optional()
    .map_err(db_error)?
    .ok_or_else(|| "Register the slot first".into())
}

fn read_endpoint(row: &Row<'_>) -> rusqlite::Result<Endpoint> {
    Ok(Endpoint {
        driver: row.get(0)?,
        profile: row.get(1)?,
        host: row.get(2)?,
    })
}

fn entries(db: &Connection, now: u64) -> Result<Vec<Entry>, String> {
    let mut query = db
        .prepare(
            "SELECT driver, profile, host, s.provider, s.number, observed_at, observation,
                CASE WHEN busy_until > ?1 THEN busy_until END
         FROM fleet f JOIN slots s ON s.seq = f.slot ORDER BY s.seq",
        )
        .map_err(db_error)?;
    let mut rows = query.query([now]).map_err(db_error)?;
    let mut items = Vec::new();
    while let Some(row) = rows.next().map_err(db_error)? {
        let endpoint = read_endpoint(row).map_err(db_error)?;
        validate_endpoint(&endpoint)?;
        let raw: Option<String> = row.get(6).map_err(db_error)?;
        let observation = raw
            .map(|json| serde_json::from_str(&json))
            .transpose()
            .map_err(|_| "Invalid stored CLI observation")?;
        if let Some(sample) = &observation {
            validate_observation(sample)?;
        }
        items.push(Entry {
            key: Key {
                provider: row.get(3).map_err(db_error)?,
                number: row.get(4).map_err(db_error)?,
            },
            endpoint,
            observed_at: row.get(5).map_err(db_error)?,
            observation,
            busy_until: row.get(7).map_err(db_error)?,
        });
    }
    if db.table_exists(None, "device_pins").map_err(db_error)? {
        for item in &mut items {
            let seq = slot(db, &item.key)?;
            let expected: Option<String> = db
                .query_row(
                    "SELECT identity FROM device_pins WHERE slot=?1",
                    [seq],
                    |r| r.get::<_, Option<String>>(0),
                )
                .optional()
                .map_err(db_error)?
                .flatten();
            if expected.is_some()
                && item.observation.as_ref().and_then(|o| o.identity.as_ref()) != expected.as_ref()
            {
                item.observation = None;
            }
        }
    }
    Ok(items)
}

struct Choice<'a> {
    entry: &'a Entry,
    identity: &'a str,
    model: &'a str,
    headroom: f64,
    reset: u64,
}

fn quota(
    windows: &[Window],
    pool: Option<&str>,
    request: &Request,
    now: u64,
) -> Option<(f64, u64)> {
    if windows.is_empty() {
        return request.allow_unknown.then_some((0.0, u64::MAX));
    }
    let mut headroom = 1.0_f64;
    let mut reset = u64::MAX;
    let mut found = false;
    let mut has_groups = false;
    let mut single_group = None;
    for window in windows {
        if window.pool != "*" {
            has_groups = true;
            if let Some(group) = pool {
                if group != window.pool {
                    continue;
                }
            } else if *single_group.get_or_insert(&window.pool) != &window.pool {
                return None;
            }
            found = true;
        }
        headroom = headroom.min(window.remaining?);
        reset = reset.min(window.reset.unwrap_or(u64::MAX));
    }
    ((!has_groups || found) && headroom > request.reserve && reset > now)
        .then_some((headroom, reset))
}

pub(crate) fn same_slot(left: &Key, right: &Key) -> bool {
    left.number == right.number && provider_key(&left.provider) == provider_key(&right.provider)
}

fn choose<'a>(items: &'a [Entry], req: &'a Request, now: u64) -> Option<Choice<'a>> {
    let mut excluded: HashSet<&str> = items
        .iter()
        .filter(|item| item.busy_until.is_some_and(|end| end > now))
        .filter_map(|item| item.observation.as_ref()?.identity.as_deref())
        .collect();
    if let Some(id) = &req.exclude_identity {
        excluded.insert(id);
    }
    let mut best: Option<Choice<'_>> = None;
    for item in items {
        let (Some(sample), Some(at)) = (&item.observation, item.observed_at) else {
            continue;
        };
        let Some(identity) = sample.identity.as_deref() else {
            continue;
        };
        if excluded.contains(identity)
            || !sample.signed_in
            || !sample.executable
            || !matches!(now.checked_sub(at), Some(0..=600))
            || !req.include.is_empty() && !req.include.iter().any(|k| same_slot(k, &item.key))
            || req.key.as_ref().is_some_and(|k| !same_slot(k, &item.key))
            || req.exclude.iter().any(|k| same_slot(k, &item.key))
        {
            continue;
        }
        let explicit = req.model.as_deref();
        let fallback = explicit
            .filter(|_| req.allow_unknown && sample.models.is_empty())
            .map(|id| (id, None));
        let models = sample
            .models
            .iter()
            .map(|m| (m.id.as_str(), m.pool.as_deref()));
        for (model, pool) in models.chain(fallback) {
            if explicit.is_some_and(|id| id != model) {
                continue;
            }
            let Some((headroom, reset)) = quota(&sample.windows, pool, req, now) else {
                continue;
            };
            if best.as_ref().is_none_or(|b| {
                headroom > b.headroom || (headroom == b.headroom && reset < b.reset)
            }) {
                best = Some(Choice {
                    entry: item,
                    identity,
                    model,
                    headroom,
                    reset,
                });
            }
        }
    }
    best
}

pub fn available(entry: &Entry, now: u64) -> bool {
    if validate_endpoint(&entry.endpoint).is_err()
        || entry
            .observation
            .as_ref()
            .is_none_or(|s| validate_observation(s).is_err())
    {
        return false;
    }
    let request = Request {
        key: None,
        exclude: Vec::new(),
        exclude_identity: None,
        include: Vec::new(),
        model: None,
        reserve: 0.0,
        allow_unknown: false,
        ttl: 1,
    };
    choose(std::slice::from_ref(entry), &request, now).is_some()
}

fn expires(now: u64, ttl: u64) -> Result<u64, String> {
    now.checked_add(ttl)
        .filter(|&end| end > now && i64::try_from(end).is_ok())
        .ok_or_else(|| "Invalid slot lease duration".into())
}

fn acquire(
    tx: &Transaction<'_>,
    key: &Key,
    ep: &Endpoint,
    now: u64,
    until: u64,
    profile_lock: bool,
) -> Result<String, String> {
    let id = slot(tx, key)?;
    tx.query_row(
        "UPDATE fleet SET token = lower(hex(randomblob(16))), busy_until = ?1,
            profile_lock = ?2,
            observed_at = CASE WHEN NOT ?2 THEN observed_at END,
            observation = CASE WHEN NOT ?2 THEN observation END,
            valid_from = CASE WHEN ?2 THEN ?3 ELSE valid_from END
         WHERE slot = ?4 AND driver = ?5 AND profile IS ?6 AND host IS ?7
           AND (busy_until IS NULL OR busy_until <= ?3)
         RETURNING token",
        params![until, profile_lock, now, id, ep.driver, ep.profile, ep.host],
        |row| row.get(0),
    )
    .optional()
    .map_err(db_error)?
    .ok_or_else(|| "Slot is busy or connection changed".into())
}

impl Fleet {
    pub fn open(path: &Path) -> Result<Self, String> {
        let mut fleet = Self {
            slots: Slots::open(path)?,
        };
        fleet
            .slots
            .db
            .pragma_update(None, "foreign_keys", true)
            .map_err(db_error)?;
        let tx = fleet.write()?;
        tx.execute_batch(SCHEMA).map_err(db_error)?;
        tx.execute_batch(crate::devices::SCHEMA).map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(fleet)
    }

    fn write(&mut self) -> Result<Transaction<'_>, String> {
        self.slots
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)
    }

    pub fn bind(&mut self, key: &Key, endpoint: &Endpoint) -> Result<(), String> {
        validate_endpoint(endpoint)?;
        self.change_binding(key, Some(endpoint))
    }

    pub fn unbind(&mut self, key: &Key) -> Result<(), String> {
        self.change_binding(key, None)
    }

    fn change_binding(&mut self, key: &Key, desired: Option<&Endpoint>) -> Result<(), String> {
        let tx = self.write()?;
        let id = slot(&tx, key)?;
        let current = tx
            .query_row(
                "SELECT driver, profile, host, coalesce(busy_until > unixepoch(), 0)
             FROM fleet WHERE slot = ?1",
                [id],
                |row| Ok((read_endpoint(row)?, row.get::<_, bool>(3)?)),
            )
            .optional()
            .map_err(db_error)?;
        if current.as_ref().map(|(ep, _)| ep) == desired {
            return Ok(());
        }
        if current.is_some_and(|(_, busy)| busy) {
            return Err("Slot is busy".into());
        }
        tx.execute("DELETE FROM fleet WHERE slot = ?1", [id])
            .map_err(db_error)?;
        if let Some(ep) = desired {
            let inserted = tx
                .execute(
                    "INSERT INTO fleet(slot, driver, profile, host) VALUES (?1, ?2, ?3, ?4)
                 ON CONFLICT DO NOTHING",
                    params![id, ep.driver, ep.profile, ep.host],
                )
                .map_err(db_error)?;
            if inserted == 0 {
                return Err("CLI profile already bound to another slot".into());
            }
        }
        tx.commit().map_err(db_error)
    }

    pub fn list(&self, now: u64) -> Result<Vec<Entry>, String> {
        entries(&self.slots.db, now)
    }

    pub fn read(path: &Path, now: u64) -> Result<Vec<Entry>, String> {
        let slots = Slots::open_read(path)?;
        let connected: bool = slots.db.query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'fleet')",
            [],
            |row| row.get(0),
        ).map_err(db_error)?;
        if !connected {
            slots.list()?;
            return Ok(Vec::new());
        }
        entries(&slots.db, now)
    }

    pub fn observe(
        &mut self,
        key: &Key,
        endpoint: &Endpoint,
        observation: &Observation,
        now: u64,
    ) -> Result<(), String> {
        validate_endpoint(endpoint)?;
        validate_observation(observation)?;
        let raw = serde_json::to_string(observation).map_err(|_| "Invalid CLI observation")?;
        let tx = self.write()?;
        let id = slot(&tx, key)?;
        let updated = tx
            .execute(
                "UPDATE fleet SET observed_at = ?1, observation = ?2
             WHERE slot = ?3 AND driver = ?4 AND profile IS ?5 AND host IS ?6
               AND coalesce(observed_at, valid_from) <= ?1
               AND (busy_until IS NULL OR busy_until <= ?1)",
                params![
                    now,
                    raw,
                    id,
                    endpoint.driver,
                    endpoint.profile,
                    endpoint.host
                ],
            )
            .map_err(db_error)?;
        if updated == 0 {
            return Err("Stale CLI observation or changed connection".into());
        }
        if let Some(identity) = &observation.identity
            && observation.signed_in
        {
            tx.execute(
                "UPDATE device_pins SET identity=?1 WHERE slot=?2 AND identity IS NULL",
                params![identity, id],
            )
            .map_err(db_error)?;
        }
        tx.commit().map_err(db_error)
    }

    pub fn lock_profile(
        &mut self,
        key: &Key,
        endpoint: &Endpoint,
        ttl: u64,
        now: u64,
    ) -> Result<String, String> {
        validate_endpoint(endpoint)?;
        let until = expires(now, ttl)?;
        let tx = self.write()?;
        let token = acquire(&tx, key, endpoint, now, until, true)?;
        tx.commit().map_err(db_error)?;
        Ok(token)
    }

    pub fn reserve(&mut self, request: &Request, now: u64) -> Result<Option<Reservation>, String> {
        let until = expires(now, request.ttl)?;
        if !(0.0..=1.0).contains(&request.reserve)
            || request.model.as_deref().is_some_and(|id| !valid_model(id))
        {
            return Err("Invalid reserve fraction or model ID".into());
        }
        if request.reserve == 1.0 {
            return Ok(None);
        }
        let tx = self.write()?;
        let items = entries(&tx, now)?;
        let Some(Choice {
            entry,
            model,
            identity,
            ..
        }) = choose(&items, request, now)
        else {
            return Ok(None);
        };
        let token = acquire(&tx, &entry.key, &entry.endpoint, now, until, false)?;
        let device = tx
            .query_row(
                "SELECT node FROM device_pins WHERE slot=?1",
                [slot(&tx, &entry.key)?],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(Some(Reservation {
            device,
            key: entry.key.clone(),
            endpoint: entry.endpoint.clone(),
            identity: identity.to_owned(),
            model: model.to_owned(),
            token,
        }))
    }

    pub(crate) fn update_telemetry(
        path: &Path,
        previous: &Entry,
        next: &Observation,
        now: u64,
    ) -> Result<(), String> {
        let changed = "Claude slot changed or busy. Refresh the slot";
        let old = previous.observation.as_ref().ok_or(changed)?;
        if previous.endpoint.driver != "claude"
            || previous.endpoint.host.is_some()
            || !old.signed_in
            || old.identity.is_none()
            || !next.signed_in
            || next.identity != old.identity
            || next.executable
            || next.telemetry_at.is_none_or(|t| t > now)
            || next.telemetry_at < old.telemetry_at
        {
            return Err(changed.into());
        }
        validate_observation(next)?;
        let raw = serde_json::to_string(next).map_err(|_| changed)?;
        let mut db = Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE)
            .map_err(db_error)?;
        db.busy_timeout(std::time::Duration::from_millis(250))
            .map_err(db_error)?;
        // Compare the typed observation under a write lock. Reserializing a
        // percentage can change its decimal spelling without changing the row.
        let tx = db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let id = slot(&tx, &previous.key)?;
        let current: String = tx
            .query_row(
                "SELECT observation FROM fleet
                 WHERE slot = ?1 AND driver = 'claude' AND host IS NULL
                   AND profile IS ?2 AND observed_at = ?3
                   AND (busy_until IS NULL OR busy_until <= ?4)",
                params![id, previous.endpoint.profile, previous.observed_at, now],
                |row| row.get(0),
            )
            .map_err(|_| changed)?;
        if serde_json::from_str::<Observation>(&current).as_ref().ok() != Some(old) {
            return Err(changed.into());
        }
        let updated = tx
            .execute(
                "UPDATE fleet SET observation = ?1 WHERE slot = ?2",
                params![raw, id],
            )
            .map_err(db_error)?;
        if updated != 1 {
            return Err(changed.into());
        }
        tx.commit().map_err(db_error)
    }

    pub fn consume(&mut self, token: &str, now: u64) -> Result<(), String> {
        let tx = self.write()?;
        let identity: String = tx
            .query_row(
                "SELECT json_extract(observation, '$.identity') FROM fleet
             WHERE token = ?1 AND profile_lock = 0",
                [token],
                |row| row.get(0),
            )
            .optional()
            .map_err(db_error)?
            .ok_or("Unknown or stale slot lease")?;
        tx.execute(
            "UPDATE fleet SET observed_at = NULL, observation = NULL, valid_from = max(valid_from, ?1)
             WHERE token = ?2 OR (
                 json_extract(observation, '$.identity') = ?3
                 AND (busy_until IS NULL OR busy_until <= ?1)
             )",
            params![now, token, identity],
        ).map_err(db_error)?;
        release_token(&tx, token)?;
        tx.commit().map_err(db_error)
    }

    pub fn release(&mut self, token: &str) -> Result<(), String> {
        let tx = self.write()?;
        release_token(&tx, token)?;
        tx.commit().map_err(db_error)
    }
}

fn release_token(tx: &Transaction<'_>, token: &str) -> Result<(), String> {
    let updated = tx
        .execute(
            "UPDATE fleet SET token = NULL, busy_until = NULL, profile_lock = 0 WHERE token = ?1",
            [token],
        )
        .map_err(db_error)?;
    if updated == 0 {
        return Err("Unknown or stale slot lease".into());
    }
    Ok(())
}

#[cfg(test)]
#[path = "tests.rs"]
mod tests;
