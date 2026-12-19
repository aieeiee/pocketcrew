use super::*;
use crate::fleet::Window;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Input {
    lead: String,
    runtime: String,
    provider: String,
    subject: String,
    measured_at: u64,
    windows: Vec<Window>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Report {
    runtime: String,
    provider: String,
    fingerprint: String,
    measured_at: u64,
    windows: Vec<Window>,
}

impl Report {
    fn valid(&self) -> bool {
        matches!(self.runtime.as_str(), "hermes" | "native")
            && matches!(
                self.provider.as_str(),
                "agy" | "codex" | "claude" | "nous" | "openrouter" | "google"
            )
            && self.fingerprint.len() == 64
            && self.fingerprint.bytes().all(|b| b.is_ascii_hexdigit())
            && self.measured_at <= now()
            && now().saturating_sub(self.measured_at) <= 86400
            && !self.windows.is_empty()
            && self.windows.len() <= 16
            && self.windows.iter().all(|w| {
                (matches!(
                    w.pool.as_str(),
                    "*" | "Gemini Models" | "Claude and GPT models"
                ) || (self.provider == "google" && w.pool == "Google AI Ultra"))
                    && matches!(w.name.as_str(), "5h" | "weekly" | "daily" | "monthly")
                    && w.remaining.is_some_and(|v| (0.0..=1.0).contains(&v))
                    && w.reset
                        .is_none_or(|v| v > self.measured_at && v - self.measured_at <= 366 * 86400)
            })
    }
}

fn prepare(input: Input) -> Result<Report, String> {
    let subject = input.subject.trim().to_ascii_lowercase();
    let fingerprint = if let Some(id) = crate::provider::identity(&input.provider, &subject) {
        id
    } else if matches!(input.provider.as_str(), "nous" | "openrouter" | "google")
        && subject.contains('@')
        && subject.len() <= 254
        && !subject.contains(|c: char| c.is_whitespace() || c.is_control())
        && subject
            .split_once('@')
            .is_some_and(|(a, b)| !a.is_empty() && !b.is_empty() && !b.contains('@'))
    {
        format!(
            "{:x}",
            Sha256::digest(format!(
                "pocketcrew-identity-v1\0{}\0{}",
                input.provider, subject
            ))
        )
    } else {
        return Err("unverified provider subject".into());
    };
    let report = Report {
        runtime: input.runtime,
        provider: input.provider,
        fingerprint,
        measured_at: input.measured_at,
        windows: input.windows,
    };
    if !report.valid() {
        return Err("invalid quota report".into());
    }
    Ok(report)
}

pub fn submit(path: &Path, raw: &[u8]) -> Result<(), String> {
    let input: Input = serde_json::from_slice(raw).map_err(|_| "invalid guardian input")?;
    if !pairing::saved(path)?
        .iter()
        .any(|p| p["role"] == "guest" && p["id"] == input.lead)
    {
        return Err("unknown paired lead".into());
    }
    let key = format!("guardian-out-{}", input.lead);
    let report = prepare(input)?;
    let mut data = serde_json::to_value(report).map_err(|_| ERROR)?;
    let mut bytes = [0u8; 16];
    getrandom::getrandom(&mut bytes).map_err(|_| ERROR)?;
    data["nonce"] = json!(format!("{:032x}", u128::from_be_bytes(bytes)));
    let target = path.with_extension("monitor.sqlite");
    if target.is_symlink() {
        return Err(ERROR.into());
    }
    let mut db = Connection::open(target).map_err(|_| ERROR)?;
    let tx = db
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .map_err(|_| ERROR)?;
    tx.execute_batch("CREATE TABLE IF NOT EXISTS guardian_outbox(seq INTEGER PRIMARY KEY, target TEXT NOT NULL, body TEXT NOT NULL)").map_err(|_|ERROR)?;
    tx.execute(
        "INSERT INTO guardian_outbox(target,body) VALUES(?1,?2)",
        params![key, data.to_string()],
    )
    .map_err(|_| ERROR)?;
    tx.execute("DELETE FROM guardian_outbox WHERE target=?1 AND seq NOT IN (SELECT seq FROM guardian_outbox WHERE target=?1 ORDER BY seq DESC LIMIT 64)",[key]).map_err(|_|ERROR)?;
    tx.commit().map_err(|_| ERROR.into())
}

pub(crate) fn offer(path: &Path, peer: &str, ack: Option<&str>) -> Option<Value> {
    let target = path.with_extension("monitor.sqlite");
    if !target.exists() || target.is_symlink() {
        return None;
    }
    let db = Connection::open(target).ok()?;
    let key = format!("guardian-out-{peer}");
    if let Some(ack) = ack {
        db.execute(
            "DELETE FROM guardian_outbox WHERE target=?1 AND json_extract(body,'$.nonce')=?2",
            params![key, ack],
        )
        .ok()?;
    }
    let body: String = db
        .query_row(
            "SELECT body FROM guardian_outbox WHERE target=?1 ORDER BY seq LIMIT 1",
            [key],
            |r| r.get(0),
        )
        .ok()?;
    serde_json::from_str(&body).ok()
}

pub(crate) fn receive(path: &Path, peer: &str, mut data: Value) -> Option<String> {
    let nonce = data.as_object_mut()?.remove("nonce")?.as_str()?.to_owned();
    if nonce.len() != 32 || !nonce.bytes().all(|c| c.is_ascii_hexdigit()) {
        return None;
    }
    let Ok(report) = serde_json::from_value::<Report>(data) else {
        return Some(nonce);
    };
    let clock = now();
    if report.measured_at > clock && report.measured_at <= clock.saturating_add(45) {
        return None;
    }
    if !report.valid() {
        return Some(nonce);
    }
    let slot = ledger::resolve(path, &report.provider, &report.fingerprint, true).ok()?;
    let row = json!({"slot":slot,"signed_in":true,"windows":report.windows});
    ledger::record(path, report.measured_at, std::slice::from_ref(&row)).ok()?;
    let mut connection = crate::slots::Slots::open(path).ok()?.db;
    let db = connection
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .ok()?;
    db.execute_batch("CREATE TABLE IF NOT EXISTS guardian_routes(peer TEXT,runtime TEXT,provider TEXT,slot INTEGER,at INTEGER,PRIMARY KEY(peer,runtime,provider))").ok()?;
    db.execute_batch("CREATE TABLE IF NOT EXISTS guardian_latest(peer TEXT,runtime TEXT,provider TEXT,slot INTEGER,at INTEGER,windows TEXT NOT NULL,PRIMARY KEY(peer,runtime,provider))").ok()?;
    db.execute("INSERT INTO guardian_routes VALUES(?1,?2,?3,?4,?5)
        ON CONFLICT(peer,runtime,provider) DO UPDATE SET slot=excluded.slot,at=excluded.at WHERE excluded.at>guardian_routes.at",
        params![peer,report.runtime,report.provider,slot["number"].as_u64()?,report.measured_at]).ok()?;
    db.execute("INSERT INTO guardian_latest SELECT peer,runtime,provider,slot,at,?5 FROM guardian_routes
        WHERE peer=?1 AND runtime=?2 AND provider=?3 AND at=?4 AND slot=?6
        ON CONFLICT(peer,runtime,provider) DO UPDATE SET slot=excluded.slot,at=excluded.at,windows=excluded.windows WHERE excluded.at>guardian_latest.at",
        params![peer,report.runtime,report.provider,report.measured_at,row["windows"].to_string(),slot["number"].as_u64()?]).ok()?;
    db.commit().ok()?;
    Some(nonce)
}

pub fn routes(path: &Path) -> Value {
    fn load(path: &Path) -> Option<Vec<Value>> {
        let db = crate::slots::Slots::open_read(path).ok()?.db;
        let legacy = "SELECT g.peer,g.runtime,g.provider,g.slot,g.at,
            (SELECT q.windows FROM quota_samples q WHERE q.slot=s.seq AND q.at=g.at)
            FROM guardian_routes g JOIN slots s ON s.provider_key=g.provider AND s.number=g.slot
            ORDER BY g.at DESC LIMIT 64";
        let mut q = db.prepare("SELECT g.peer,g.runtime,g.provider,g.slot,g.at,coalesce(l.windows,
            (SELECT q.windows FROM quota_samples q WHERE q.slot=s.seq AND q.at=g.at))
            FROM guardian_routes g JOIN slots s ON s.provider_key=g.provider AND s.number=g.slot
            LEFT JOIN guardian_latest l ON l.peer=g.peer AND l.runtime=g.runtime AND l.provider=g.provider AND l.slot=g.slot AND l.at=g.at
            ORDER BY g.at DESC LIMIT 64").or_else(|_|db.prepare(legacy)).ok()?;
        q.query_map([],|r|{
            let at:u64=r.get(4)?;
            let ttl=if r.get::<_,String>(1)?=="hermes" && r.get::<_,String>(2)?=="google" {1200} else {600};
            let stale=now().checked_sub(at).is_none_or(|age|age>ttl);
            let windows=r.get::<_,Option<String>>(5)?.and_then(|raw|serde_json::from_str::<Value>(&raw).ok());
            let usage=if stale {"unknown"}else{super::usage(&json!({"signed_in":true,"windows":windows}),now())};
            Ok(json!({"peer":r.get::<_,String>(0)?,"runtime":r.get::<_,String>(1)?,"provider":r.get::<_,String>(2)?,"number":r.get::<_,u64>(3)?,"at":at,"stale":stale,"usage":usage,"observe_only":true}))
        }).ok()?.collect::<Result<Vec<_>,_>>().ok()
    }
    json!(load(path).unwrap_or_default())
}

#[cfg(test)]
#[test]
fn hermes_google_is_distinct_from_agy() {
    let report = |provider: &str| {
        let data = json!({"lead":"l","runtime":"hermes","provider":provider,"subject":"demo@example.invalid","measured_at":now(),"windows":[{"pool":"Gemini Models","name":"weekly","remaining":0.0,"reset":now()+600}]});
        prepare(serde_json::from_value(data).unwrap()).unwrap()
    };
    assert_ne!(report("google").fingerprint, report("agy").fingerprint);
    let mut data = json!({"lead":"l","runtime":"hermes","provider":"google","subject":"demo@example.invalid","measured_at":now(),"windows":[{"pool":"Google AI Ultra","name":"monthly","remaining":0.25,"reset":now()+600}]});
    assert!(prepare(serde_json::from_value(data.clone()).unwrap()).is_ok());
    data["provider"] = json!("agy");
    assert!(prepare(serde_json::from_value(data).unwrap()).is_err());
}

#[cfg(test)]
#[test]
fn two_routes_keep_their_observed_usage_after_identical_samples_coalesce() {
    let dir = std::env::temp_dir().join(format!("crew-route-{}-{}", std::process::id(), now()));
    std::fs::create_dir(&dir).unwrap();
    let path = dir.join("slots.db");
    crate::fleet::Fleet::open(&path).unwrap();
    let report = |at: u64| json!({"nonce":"0".repeat(32),"runtime":"hermes","provider":"google","fingerprint":"a".repeat(64),"measured_at":at,"windows":[{"name":"monthly","pool":"Google AI Ultra","remaining":0.88,"reset":null}]});
    let t = now();
    assert!(receive(&path, "first", report(t + 20)).is_none());
    assert!(receive(&path, "first", report(t - 901)).is_some());
    assert!(receive(&path, "second", report(t - 900)).is_some());
    let current = routes(&path);
    assert_eq!(current.as_array().unwrap().len(), 2);
    assert!(
        current
            .as_array()
            .unwrap()
            .iter()
            .all(|r| r["number"] == 1 && r["usage"] == "remaining")
    );
    assert_eq!(ledger::history(&path).as_array().unwrap().len(), 1);
    std::fs::remove_file(path).unwrap();
    std::fs::remove_dir(dir).unwrap();
}
