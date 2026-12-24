use super::*;
use crate::slots::Slots;

use rusqlite::{OptionalExtension, TransactionBehavior};

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS observed_logins(
 identity TEXT PRIMARY KEY,
 slot INTEGER NOT NULL UNIQUE REFERENCES slots(seq)
) STRICT;
CREATE TABLE IF NOT EXISTS quota_samples(
 slot INTEGER NOT NULL REFERENCES slots(seq),
 at INTEGER NOT NULL,
 windows TEXT NOT NULL,
 PRIMARY KEY(slot, at)
) STRICT;";

pub(super) fn write(
    path: &Path,
    apply: impl FnOnce(&rusqlite::Transaction) -> rusqlite::Result<Value>,
) -> Result<Value, String> {
    let mut slots = Slots::open(path)?;
    let tx = slots
        .db
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(|_| ERROR)?;
    tx.execute_batch(SCHEMA).map_err(|_| ERROR)?;
    let value = apply(&tx).map_err(|_| ERROR)?;
    tx.commit().map_err(|_| ERROR)?;
    Ok(value)
}

pub(super) fn resolve(
    path: &Path,
    driver: &str,
    identity: &str,
    register: bool,
) -> Result<Value, String> {
    let provider = match driver {
        "nous" => "Nous",
        "openrouter" => "OpenRouter",
        "google" => "Google",
        _ => devices::name(driver)?,
    };
    if identity.len() != 64 || !identity.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(ERROR.into());
    }
    write(path, |tx| {
        resolve_in(tx, driver, provider, identity, register)
    })
}

pub(super) fn resolve_in(
    tx: &rusqlite::Transaction,
    driver: &str,
    provider: &str,
    identity: &str,
    register: bool,
) -> rusqlite::Result<Value> {
    let request = format!("monitor.{identity}");
    let prior=tx.query_row(
            "SELECT s.seq,s.provider,s.number FROM slots s
             LEFT JOIN device_pins d ON d.slot=s.seq
             LEFT JOIN observed_logins a ON a.slot=s.seq
             WHERE s.provider_key=?1 AND (a.identity=?2 OR d.identity=?2 OR (s.request_id=?3 AND d.identity IS NULL))
             AND (a.identity IS NULL OR a.identity=?2)
             ORDER BY a.identity IS NULL,s.number LIMIT 1",
            params![driver,identity,request],|r|Ok((r.get::<_,i64>(0)?,r.get::<_,String>(1)?,r.get::<_,u64>(2)?))
        ).optional()?;
    let (seq, name, number) = if let Some(existing) = prior {
        existing
    } else if register {
        tx.query_row("INSERT INTO slots(request_id,provider_key,provider,number)
              SELECT ?1,?2,coalesce((SELECT provider FROM slots WHERE provider_key=?2 LIMIT 1),?3),coalesce(max(number),0)+1 FROM slots WHERE provider_key=?2
              RETURNING seq,provider,number",params![request,driver,provider],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?)))?
    } else {
        return Ok(Value::Null);
    };
    tx.execute(
        "INSERT OR IGNORE INTO observed_logins(identity,slot) VALUES(?1,?2)",
        params![identity, seq],
    )?;
    let bound: i64 = tx.query_row(
        "SELECT slot FROM observed_logins WHERE identity=?1",
        [identity],
        |r| r.get(0),
    )?;
    if bound != seq {
        return Err(rusqlite::Error::InvalidQuery);
    }
    Ok(json!({"provider":name,"number":number}))
}

pub(super) fn record(path: &Path, at: u64, rows: &[Value]) -> Result<(), String> {
    write(path, |tx| record_in(tx, at, rows)).map(|_| ())
}

pub(super) fn record_in(
    tx: &rusqlite::Transaction,
    at: u64,
    rows: &[Value],
) -> rusqlite::Result<Value> {
    for row in rows {
        if row["signed_in"] != true {
            continue;
        }
        let key = &row["slot"];
        let (Some(provider), Some(number)) = (key["provider"].as_str(), key["number"].as_u64())
        else {
            continue;
        };
        let Some(windows) = row["windows"].as_array() else {
            continue;
        };
        if !windows.iter().any(|w| {
            w["remaining"]
                .as_f64()
                .is_some_and(|r| (0.0..=1.0).contains(&r))
        }) {
            continue;
        }
        let raw = serde_json::to_string(windows).map_err(|_| rusqlite::Error::InvalidQuery)?;
        let seq: i64 = tx.query_row(
            "SELECT seq FROM slots WHERE provider_key=?1 AND number=?2",
            params![provider.to_lowercase(), number],
            |r| r.get(0),
        )?;
        let last = tx
            .query_row(
                "SELECT at,windows FROM quota_samples WHERE slot=?1 ORDER BY at DESC LIMIT 1",
                [seq],
                |r| Ok((r.get::<_, u64>(0)?, r.get::<_, String>(1)?)),
            )
            .optional()?;
        if let Some((old, body)) = last {
            if old >= at {
                continue;
            }
            if body == raw {
                tx.execute(
                    "UPDATE quota_samples SET at=?1 WHERE slot=?2 AND at=?3",
                    params![at, seq, old],
                )?;
                continue;
            }
        }
        tx.execute(
            "INSERT INTO quota_samples VALUES(?1,?2,?3)",
            params![seq, at, raw],
        )?;
        tx.execute("DELETE FROM quota_samples WHERE slot=?1 AND at < (SELECT at FROM quota_samples WHERE slot=?1 ORDER BY at DESC LIMIT 1 OFFSET 2047)",[seq])?;
    }
    Ok(Value::Null)
}

pub fn history(path: &Path) -> Value {
    query(path, 5).unwrap_or_else(|_| json!([]))
}

pub fn archive(path: &Path) -> Result<Value, String> {
    query(path, 2048)
}

fn query(path: &Path, limit: usize) -> Result<Value, String> {
    let slots = Slots::open_read(path)?;
    if !slots
        .db
        .table_exists(None, "quota_samples")
        .map_err(|_| ERROR)?
    {
        return Ok(json!([]));
    }
    let mut stmt=slots.db.prepare("SELECT s.provider,s.number,q.at,q.windows FROM slots s JOIN quota_samples q ON q.slot=s.seq
        WHERE q.at IN (SELECT at FROM quota_samples WHERE slot=s.seq ORDER BY at DESC LIMIT ?1) ORDER BY s.seq,q.at DESC").map_err(|_|ERROR)?;
    let samples=stmt.query_map([limit],|row|{
        let raw:String=row.get(3)?;
        let windows:Vec<crate::fleet::Window>=serde_json::from_str(&raw).map_err(|_|rusqlite::Error::InvalidQuery)?;
        Ok(json!({"slot":{"provider":row.get::<_,String>(0)?,"number":row.get::<_,u64>(1)?},"at":row.get::<_,u64>(2)?,"windows":windows}))
    }).map_err(|_|ERROR)?.collect::<Result<Vec<_>,_>>().map_err(|_|ERROR)?;
    Ok(Value::Array(samples))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn concurrent_returns_and_history_stay_separate() {
        let root = std::env::temp_dir().join(format!("pc-ledger-{}-{}", std::process::id(), now()));
        std::fs::create_dir(&root).unwrap();
        let path = root.join("slots.db");
        crate::fleet::Fleet::open(&path).unwrap();
        let a = "a".repeat(64);
        let b = "b".repeat(64);
        let first = resolve(&path, "agy", &a, true).unwrap();
        let second = resolve(&path, "agy", &b, true).unwrap();
        assert_ne!(first, second);
        assert_eq!(resolve(&path, "agy", &a, true).unwrap(), first);
        thread::scope(|scope| {
            for _ in 0..4 {
                scope.spawn(|| {
                    assert_eq!(resolve(&path, "agy", &b, true).unwrap(), second);
                    assert_eq!(
                        resolve(&path, "agy", &"c".repeat(64), true).unwrap()["number"],
                        3
                    );
                });
            }
        });
        assert_eq!(Slots::read(&path).unwrap().len(), 3);
        let sample = |slot: &Value, remaining: f64, reset: u64| json!({"signed_in":true,"slot":slot,"windows":[{"name":"weekly","pool":"Gemini Models","remaining":remaining,"reset":reset}]});
        record(
            &path,
            10,
            &[sample(&first, 0.0, 11), sample(&second, 0.7, 99)],
        )
        .unwrap();
        record(
            &path,
            12,
            &[sample(&first, 1.0, 90), sample(&second, 0.7, 99)],
        )
        .unwrap();
        record(
            &path,
            13,
            &[json!({"slot":first,"signed_in":true,"windows":[]})],
        )
        .unwrap();
        record(&path, 9, &[sample(&first, 0.5, 11)]).unwrap();
        let data = history(&path);
        assert_eq!(data.as_array().unwrap().len(), 3);
        assert_eq!(data[0]["windows"][0]["remaining"], 1.0);
        assert_eq!(data[1]["windows"][0]["reset"], 11);
        assert_eq!(data[2]["slot"], second);
        assert_eq!(data[2]["at"], 12);
        assert!(!data.to_string().contains(&a));
        std::fs::remove_file(path).unwrap();
        std::fs::remove_dir(root).unwrap();
    }
}
