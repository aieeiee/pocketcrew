//! A peer can request a diagnostic or text inference, never a command or path.
//! Each guest records a receipt *before* starting work. Unknown outcomes fail
//! closed: retrying delivery cannot issue another paid or metered request.
use crate::{bootstrap, fleet::Endpoint, provider};
use rusqlite::{Connection, OpenFlags, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    path::Path,
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

const ERR: &str = "worker_registry_unavailable";
const RESERVE: u8 = 20;
const MAX_OUTPUT: usize = 16384;
type Db<T> = rusqlite::Result<T>;

pub(crate) fn open(path: &Path) -> Db<Connection> {
    let db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
    db.busy_timeout(Duration::from_millis(1500))?;
    let app: i32 = db.query_row("PRAGMA application_id", [], |r| r.get(0))?;
    if app != i32::from_be_bytes(*b"PCSL") {
        return Err(rusqlite::Error::InvalidQuery);
    }
    db.execute_batch("
        CREATE TABLE IF NOT EXISTS peer_grants(peer TEXT PRIMARY KEY, driver TEXT NOT NULL, account TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS peer_outbox(id TEXT PRIMARY KEY,peer TEXT NOT NULL,driver TEXT NOT NULL,prompt TEXT NOT NULL,state TEXT NOT NULL,output TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS peer_pending ON peer_outbox(peer,state);
        CREATE TABLE IF NOT EXISTS peer_receipts(peer TEXT NOT NULL,id TEXT NOT NULL,driver TEXT NOT NULL,started INTEGER NOT NULL DEFAULT (unixepoch()),state TEXT NOT NULL,output TEXT NOT NULL DEFAULT '',PRIMARY KEY(peer,id));")?;
    Ok(db)
}
fn id_ok(id: &str) -> bool {
    id.len() == 32 && id.bytes().all(|c| c.is_ascii_hexdigit())
}
fn valid(driver: &str, prompt: &str) -> bool {
    match driver {
        "diagnostic" => prompt.is_empty(),
        "codex" | "agy" => {
            !prompt.trim().is_empty() && prompt.len() <= 8192 && !prompt.contains('\0')
        }
        _ => false,
    }
}
fn endpoint(driver: &str) -> Endpoint {
    Endpoint {
        driver: driver.into(),
        host: None,
        profile: None,
    }
}
pub fn drivers() -> Value {
    let home = std::env::home_dir();
    json!(
        ["codex", "agy"]
            .into_iter()
            .filter(|d| home
                .as_ref()
                .is_some_and(|h| provider::locate(d, h).is_ok()))
            .collect::<Vec<_>>()
    )
}
pub fn authorize(registry: &Path, peer_id: &str, driver: &str) -> Result<(), String> {
    if !id_ok(peer_id) || !matches!(driver, "" | "codex" | "agy") {
        return Err("invalid_worker".into());
    }
    let account = if driver.is_empty() {
        String::new()
    } else {
        let sample = provider::probe(&endpoint(driver)).map_err(|_| "worker_login_unavailable")?;
        sample
            .identity
            .filter(|v| sample.signed_in && sample.executable && v.len() == 64)
            .ok_or("worker_login_unavailable")?
    };
    let action = || -> Db<()> {
        let mut db = open(registry)?;
        let tx = db.transaction()?;
        tx.execute("DELETE FROM peer_grants WHERE peer=?", [peer_id])?;
        tx.execute("UPDATE peer_receipts SET state='cancelled',output='' WHERE peer=? AND state='running' AND driver!='diagnostic'",[peer_id])?;
        if !driver.is_empty() {
            tx.execute(
                "INSERT INTO peer_grants VALUES(?,?,?)",
                params![peer_id, driver, account],
            )?;
        }
        tx.commit()
    };
    action().map_err(|_| ERR.into())
}
pub fn permissions(registry: &Path) -> Value {
    let read = || -> Db<Value> {
        let db = open(registry)?;
        let mut stmt = db.prepare("SELECT peer,driver FROM peer_grants")?;
        let mut result = json!({});
        let mut rows = stmt.query([])?;
        while let Some(r) = rows.next()? {
            result[r.get::<_, String>(0)?] = json!(r.get::<_, String>(1)?);
        }
        Ok(result)
    };
    read().unwrap_or_else(|_| json!({}))
}
pub fn revoke(registry: &Path, peer_id: &str) -> Result<(), String> {
    let action = || -> Db<()> {
        let mut db = open(registry)?;
        let tx = db.transaction()?;
        tx.execute("DELETE FROM peer_grants WHERE peer=?", [peer_id])?;
        tx.execute(
            "UPDATE peer_receipts SET state='cancelled',output='' WHERE peer=?",
            [peer_id],
        )?;
        tx.execute("UPDATE peer_outbox SET state='cancelled',prompt='' WHERE peer=? AND state IN ('queued','running')",[peer_id])?;
        tx.commit()
    };
    action().map_err(|_| ERR.into())
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Job {
    id: String,
    driver: String,
    prompt: String,
}
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Delivery {
    pub text: String,
    pub binding: String,
    pub until: u64,
}
pub(crate) fn binding(id: &str, account: &str) -> String {
    use sha2::{Digest, Sha256};
    format!("{:x}", Sha256::digest(format!("delivery:{id}:{account}")))
}
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Receipt {
    id: String,
    state: String,
    output: String,
}

/// A project request has one durable ticket even when the client retries
/// after losing a response. Store a digest, not a second copy of the prompt.
pub(crate) fn submit_once(registry: &Path, scope: &str, args: &Value) -> Result<Value, String> {
    use sha2::{Digest, Sha256};
    let peer = args["device"].as_str().ok_or("missing device")?;
    let driver = args["driver"].as_str().ok_or("missing driver")?;
    let prompt = args["prompt"].as_str().unwrap_or_default();
    let request = args["request_id"]
        .as_str()
        .filter(|s| !s.trim().is_empty())
        .ok_or("missing request_id")?;
    if !id_ok(peer) || !valid(driver, prompt) || crate::slots::looks_private(prompt) {
        return Err("invalid job".into());
    }
    let key = format!("{:x}", Sha256::digest(json!([scope, request]).to_string()));
    let fingerprint = format!(
        "{:x}",
        Sha256::digest(json!([peer, driver, prompt]).to_string())
    );
    let mut db = open(registry).map_err(|_| ERR)?;
    db.execute_batch("CREATE TABLE IF NOT EXISTS peer_requests(token TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, job TEXT NOT NULL UNIQUE)").map_err(|_|ERR)?;
    let tx = db
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .map_err(|_| ERR)?;
    let old=tx.query_row("SELECT fingerprint,id,state,output FROM peer_requests JOIN peer_outbox ON job=id WHERE token=?", [&key], |r| Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?,r.get::<_,String>(2)?,r.get::<_,String>(3)?))).optional().map_err(|_|ERR)?;
    if let Some((fp, id, state, output)) = old {
        if fp != fingerprint {
            return Err("request_id conflict".into());
        }
        return Ok(json!({"id":id,"peer":peer,"driver":driver,"state":state,"output":output}));
    }
    if !crate::pairing::saved(registry)?
        .iter()
        .any(|p| p["role"] == "lead" && p["id"] == peer)
    {
        return Err("not a registered worker".into());
    }
    let job = insert(&tx, peer, driver, prompt)?;
    tx.execute(
        "INSERT INTO peer_requests VALUES(?,?,?)",
        params![key, fingerprint, job["id"].as_str()],
    )
    .map_err(|_| ERR)?;
    tx.commit().map_err(|_| ERR)?;
    Ok(job)
}

pub fn enqueue(
    registry: &Path,
    peer_id: &str,
    driver: &str,
    prompt: &str,
) -> Result<Value, String> {
    if !id_ok(peer_id) || !valid(driver, prompt) {
        return Err("invalid_job".into());
    }
    let db = open(registry).map_err(|_| ERR)?;
    insert(&db, peer_id, driver, prompt)
}
fn insert(db: &Connection, peer_id: &str, driver: &str, prompt: &str) -> Result<Value, String> {
    let id:String=db.query_row("INSERT INTO peer_outbox(id,peer,driver,prompt,state)
        SELECT lower(hex(randomblob(16))),?1,?2,?3,'queued' WHERE
        (SELECT COUNT(*) FROM peer_outbox WHERE peer=?1 AND state IN ('queued','running'))<32 RETURNING id",
        params![peer_id,driver,prompt],|r|r.get(0)).map_err(|_|"queue_unavailable")?;
    Ok(json!({"id":id,"peer":peer_id,"driver":driver,"state":"queued","output":""}))
}
pub fn list(registry: &Path) -> Value {
    let read = || -> Db<Value> {
        let db = open(registry)?;
        let mut stmt = db.prepare(
            "SELECT peer,id,driver,state,output FROM peer_outbox ORDER BY rowid DESC LIMIT 24",
        )?;
        let rows=stmt.query_map([],|r|Ok(json!({"peer":r.get::<_,String>(0)?,"id":r.get::<_,String>(1)?,"driver":r.get::<_,String>(2)?,"state":r.get::<_,String>(3)?,"output":r.get::<_,String>(4)?})))?;
        Ok(Value::Array(rows.collect::<Db<_>>()?))
    };
    read().unwrap_or_else(|_| json!([]))
}
pub fn offer(registry: &Path, peer_id: &str) -> Value {
    let read = || -> Db<Value> {
        open(registry)?.query_row("SELECT id,driver,prompt FROM peer_outbox WHERE peer=? AND state IN ('queued','running') ORDER BY rowid LIMIT 1",[peer_id],|r|Ok(json!(Job{id:r.get(0)?,driver:r.get(1)?,prompt:r.get(2)?})))
    };
    read().unwrap_or(Value::Null)
}
pub fn receive(registry: &Path, peer_id: &str, result: Value) {
    let Ok(receipt) = serde_json::from_value::<Receipt>(result) else {
        return;
    };
    if !id_ok(&receipt.id)
        || !matches!(
            receipt.state.as_str(),
            "running" | "done" | "failed" | "cancelled"
        )
        || receipt.output.len() > MAX_OUTPUT
    {
        return;
    }
    if let Ok(db) = open(registry) {
        let _=db.execute("UPDATE peer_outbox SET state=?1,output=?2,prompt=CASE WHEN ?1='running' THEN prompt ELSE '' END
            WHERE peer=?3 AND id=?4 AND state IN ('queued','running')",params![receipt.state,receipt.output,peer_id,receipt.id]);
    }
}

fn invoke(
    path: &Path,
    peer: &str,
    job: &Job,
    account: &str,
    routed: bool,
) -> Result<String, &'static str> {
    if job.driver == "diagnostic" {
        let info = bootstrap::environment().map_err(|_| "diagnostic_unavailable")?;
        return Ok(json!({"os":info["os"],"arch":info["arch"],"logical_cpus":info["resources"]["logical_cpus"],"free_bytes":info["resources"]["free_bytes"]}).to_string());
    }
    let ep = endpoint(&job.driver);
    let sample = provider::probe(&ep).map_err(|_| "worker_login_unavailable")?;
    if !sample.signed_in || !sample.executable || sample.identity.as_deref() != Some(account) {
        return Err("worker_login_changed");
    }
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    let model = sample
        .models
        .iter()
        .find(|m| {
            if routed && job.driver == "agy" && m.pool.as_deref() != Some("Gemini Models") {
                return false;
            }
            let mut windows = sample
                .windows
                .iter()
                .filter(|w| w.pool == "*" || Some(&w.pool) == m.pool.as_ref())
                .peekable();
            windows.peek().is_some()
                && windows.all(|w| {
                    w.remaining.is_some_and(|r| r > RESERVE as f64 / 100.0)
                        && w.reset.is_none_or(|reset| reset > now)
                })
        })
        .ok_or("worker_quota_unavailable")?;
    // The grant could have changed during a slow provider probe.
    let granted=open(path).and_then(|db|db.query_row(
        "SELECT 1 FROM peer_grants g JOIN peer_receipts r ON g.peer=r.peer AND g.driver=r.driver
         WHERE g.peer=? AND g.account=? AND r.id=? AND r.state='running'",params![peer,account,job.id],|_|Ok(())));
    if granted.is_err() {
        return Err("worker_not_authorized");
    }
    provider::ask(&ep, &model.id, &job.prompt, 120, account, RESERVE)
        .map_err(|_| "worker_inference_unavailable")
}

fn finish(path: &Path, peer: &str, id: &str, result: Result<String, &str>) {
    let (state, output) = match result {
        Ok(text) if text.len() <= MAX_OUTPUT => ("done", text),
        Ok(_) => ("failed", "output_too_large".into()),
        Err(err) => ("failed", err.into()),
    };
    if let Ok(db) = open(path) {
        let _ = db.execute(
            "UPDATE peer_receipts SET state=?,output=? WHERE peer=? AND id=? AND state='running'",
            params![state, output, peer, id],
        );
    }
}
fn claim(path: &Path, peer: &str, job: Job, delivery: Option<Delivery>) -> Db<Value> {
    let constrained = job.driver != "diagnostic" && crate::capacity::admit(path).is_err();
    let mut db = open(path)?;
    let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    // Interrupted calls are never replayed. A missing receipt on the sending
    // side means "poll again", not "start another process".
    tx.execute(
        "UPDATE peer_receipts SET state='failed',output='outcome_unknown'
        WHERE state='running' AND unixepoch()-started>600",
        [],
    )?;
    let previous = tx
        .query_row(
            "SELECT state,output FROM peer_receipts WHERE peer=? AND id=?",
            params![peer, job.id],
            |r| {
                Ok(Receipt {
                    id: job.id.clone(),
                    state: r.get(0)?,
                    output: r.get(1)?,
                })
            },
        )
        .optional()?;
    if let Some(receipt) = previous {
        tx.commit()?;
        return Ok(json!(receipt));
    }
    let mut account = if job.driver == "diagnostic" {
        Some(String::new())
    } else {
        tx.query_row(
            "SELECT account FROM peer_grants WHERE peer=? AND driver=?",
            params![peer, job.driver],
            |r| r.get::<_, String>(0),
        )
        .optional()?
    };
    let routed = delivery.is_some();
    if let Some(d) = delivery {
        let now = crate::control::now();
        account = account
            .filter(|a| d.until > now && d.until <= now + 120 && binding(&job.id, a) == d.binding);
    }
    let busy: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM peer_receipts WHERE state='running' AND (peer=? OR driver=?))",
        params![peer, job.driver],
        |r| r.get(0),
    )?;
    if account.is_some() && (busy || constrained) {
        tx.commit()?;
        return Ok(Value::Null);
    }
    let (state, output) = if account.is_some() {
        ("running", "")
    } else {
        ("failed", "worker_not_authorized")
    };
    tx.execute(
        "INSERT INTO peer_receipts(peer,id,driver,state,output) VALUES(?,?,?,?,?)",
        params![peer, job.id, job.driver, state, output],
    )?;
    tx.commit()?;
    let id = job.id.clone();
    if let Some(account) = account {
        let registry = path.to_owned();
        let source = peer.to_owned();
        let start = thread::Builder::new()
            .name("peer-job".into())
            .spawn(move || {
                let result = invoke(&registry, &source, &job, &account, routed);
                finish(&registry, &source, &job.id, result);
            });
        if start.is_err() {
            finish(path, peer, &id, Err("worker_unavailable"))
        }
    }
    Ok(json!({"id":id,"state":state,"output":output}))
}
pub fn execute(registry: &Path, peer_id: &str, job: Value) -> Value {
    let Ok(mut job) = serde_json::from_value::<Job>(job) else {
        return Value::Null;
    };
    let delivery = if let Some(driver) = job.driver.strip_prefix("relay_") {
        if !matches!(driver, "codex" | "agy") {
            return Value::Null;
        }
        let Ok(mut d) = serde_json::from_str::<Delivery>(&job.prompt) else {
            return Value::Null;
        };
        job.driver = driver.to_owned();
        job.prompt = std::mem::take(&mut d.text);
        Some(d)
    } else {
        None
    };
    if !id_ok(peer_id) || !id_ok(&job.id) || !valid(&job.driver, &job.prompt) {
        return Value::Null;
    }
    claim(registry, peer_id, job, delivery).unwrap_or(Value::Null)
}

#[cfg(test)]
mod tests {
    use super::*;
    const LEAD: &str = "11111111111111111111111111111111";
    const GUEST: &str = "22222222222222222222222222222222";
    fn registry() -> std::path::PathBuf {
        let mut bytes = [0_u8; 16];
        getrandom::getrandom(&mut bytes).unwrap();
        let path = std::env::temp_dir().join(format!("pc-job-{:x}.db", u128::from_ne_bytes(bytes)));
        crate::slots::Slots::open(&path).unwrap();
        path
    }
    #[test]
    fn durable_guest_receipt_after_ack_loss() {
        let lead = registry();
        let guest = registry();
        enqueue(&lead, GUEST, "diagnostic", "").unwrap();
        let job = offer(&lead, GUEST);
        assert!(offer(&lead, LEAD).is_null());
        assert_eq!(execute(&guest, LEAD, job.clone())["state"], "running");
        let start = std::time::Instant::now();
        let answer = loop {
            let result = execute(&guest, LEAD, job.clone());
            if result["state"] == "done" {
                break result;
            }
            assert!(start.elapsed() < Duration::from_secs(8), "{result}");
            thread::sleep(Duration::from_millis(20));
        };
        assert!(answer["output"].as_str().unwrap().contains("logical_cpus"));
        assert_eq!(execute(&guest, LEAD, job), answer);
        receive(&lead, LEAD, answer.clone());
        assert_eq!(list(&lead)[0]["state"], "queued");
        receive(&lead, GUEST, answer.clone());
        receive(
            &lead,
            GUEST,
            json!({"id":answer["id"],"state":"failed","output":"late"}),
        );
        assert_eq!(list(&lead)[0]["state"], "done");
        assert!(offer(&lead, GUEST).is_null());
        std::fs::remove_file(lead).unwrap();
        std::fs::remove_file(guest).unwrap();
    }
    #[test]
    fn no_inference_without_grant_or_after_revocation() {
        let path = registry();
        assert!(authorize(&path, LEAD, "shell").is_err());
        assert!(enqueue(&path, GUEST, "command", "x").is_err());
        assert!(enqueue(&path, GUEST, "codex", &"x".repeat(8193)).is_err());
        assert!(enqueue(&path, GUEST, "diagnostic", "x").is_err());
        enqueue(&path, GUEST, "codex", "hello").unwrap();
        let mut job = offer(&path, GUEST);
        let reject = execute(&path, LEAD, job.clone());
        assert_eq!(reject["output"], "worker_not_authorized");
        job["command"] = json!("x");
        assert!(execute(&path, LEAD, job).is_null());
        open(&path)
            .unwrap()
            .execute("INSERT INTO peer_grants VALUES(?,'codex','mock')", [LEAD])
            .unwrap();
        assert_eq!(permissions(&path)[LEAD], "codex");
        assert_eq!(execute(&path, LEAD, offer(&path, GUEST)), reject);
        revoke(&path, LEAD).unwrap();
        revoke(&path, GUEST).unwrap();
        assert_eq!(permissions(&path), json!({}));
        assert!(offer(&path, GUEST).is_null());
        assert_eq!(list(&path)[0]["state"], "cancelled");
        std::fs::remove_file(path).unwrap();
    }
    #[test]
    fn interrupted_job_is_not_reexecuted() {
        let path = registry();
        let job = enqueue(&path, GUEST, "diagnostic", "").unwrap();
        open(&path).unwrap().execute("INSERT INTO peer_receipts(peer,id,driver,started,state) VALUES(?,?,'diagnostic',0,'running')",params![LEAD,job["id"].as_str()]).unwrap();
        let result = execute(&path, LEAD, offer(&path, GUEST));
        assert_eq!(result["output"], "outcome_unknown");
        std::fs::remove_file(path).unwrap();
    }
}
