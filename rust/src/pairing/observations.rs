use super::*;
use crate::session_inventory::{Session, sessions};
use sha2::{Digest, Sha256};
use std::sync::{LazyLock, OnceLock};

const LIMIT: usize = 192;
static CACHE: LazyLock<Mutex<Option<(Instant, Value)>>> = LazyLock::new(Mutex::default);
static BOOT: OnceLock<String> = OnceLock::new();

fn reference(prefix: &[u8], id: &[u8]) -> String {
    let mut hash = Sha256::new();
    hash.update(b"pocketcrew-session-ref-v1\0");
    hash.update(prefix);
    hash.update(id);
    hex(&hash.finalize()[..16])
}

fn snapshot(rows: Vec<Session>, seq: u64, boot: &str) -> Value {
    let truncated = rows.len() >= LIMIT;
    let sessions: Vec<_> = rows
        .into_iter()
        .take(LIMIT)
        .map(|s| {
            let id = (s.state != "process").then(|| {
                let scoped = format!(
                    "{}\0{}\0{}",
                    s.driver,
                    s.profile.as_deref().unwrap_or_default(),
                    s.id
                );
                reference(b"local", scoped.as_bytes())
            });
            let mut row =
                json!({"session_ref":id,"driver":s.driver,"state":s.state,"source":s.source});
            if s.source == "claude_agents" && s.state != "live" {
                row["activity"] = json!(s.state);
                row["state"] = json!("live");
            }
            row
        })
        .collect();
    json!({"boot_id":boot,"seq":seq,"sampled_at":now(),"stale":false,"truncated":truncated,"sessions":sessions})
}

pub fn local_observation() -> Value {
    let mut cache = CACHE.lock().unwrap();
    if let Some((at, value)) = &*cache
        && at.elapsed() < Duration::from_secs(45)
    {
        return value.clone();
    }
    let seq = cache
        .as_ref()
        .and_then(|(_, v)| v["seq"].as_u64())
        .unwrap_or(0)
        + 1;
    let boot = BOOT.get_or_init(|| key::<16>().map(|id| hex(&id)).unwrap_or_default());
    if boot.is_empty() {
        return Value::Null;
    }
    let sample = snapshot(sessions(), seq, boot);
    *cache = Some((Instant::now(), sample.clone()));
    sample
}

pub(super) fn current(secret: &[u8; 32], ack: u64, activity: bool) -> Option<Value> {
    let cache = CACHE.try_lock().ok()?;
    let (at, previous) = cache.as_ref()?;
    if previous["seq"] == ack || at.elapsed() > Duration::from_secs(90) {
        return None;
    }
    let mut sample = previous.clone();
    sample["age"] = json!(at.elapsed().as_secs());
    drop(cache);
    sample["boot_id"] = json!(reference(secret, sample["boot_id"].as_str()?.as_bytes()));
    for row in sample["sessions"].as_array_mut()? {
        if !activity {
            row.as_object_mut()?.remove("activity");
        }
        if let Some(id) = row["session_ref"].as_str() {
            row["session_ref"] = json!(reference(secret, id.as_bytes()));
        }
    }
    Some(sample)
}

pub(super) fn changes(previous: &Value, next: &Value, ack: u64) -> Option<Value> {
    let base = if ack > 0 && previous["seq"] == ack && previous["boot_id"] == next["boot_id"] {
        if next["seq"] == ack {
            return None;
        }
        if next["seq"] == ack.saturating_add(1) {
            ack
        } else {
            0
        }
    } else {
        0
    };
    let rows = next["sessions"].as_array()?;
    let edits: Vec<_> = rows
        .iter()
        .enumerate()
        .filter(|(i, row)| base == 0 || previous["sessions"][*i] != **row)
        .map(|(i, row)| json!([i, row]))
        .collect();
    Some(
        json!({"base":base,"boot_id":next["boot_id"],"seq":next["seq"],"count":rows.len(),"edits":edits,"truncated":next["truncated"],"age":next["age"].as_u64().unwrap_or(0)}),
    )
}

fn is_ref(value: &Value) -> bool {
    value
        .as_str()
        .is_some_and(|s| s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit()))
}

fn valid(row: &Value) -> bool {
    let activity = row.get("activity");
    if let Some(value) = activity
        && (row["driver"] != "claude"
            || row["source"] != "claude_agents"
            || !matches!(
                value.as_str(),
                Some("idle" | "working" | "waiting_input" | "waiting_approval" | "blocked")
            ))
    {
        return false;
    }
    row.as_object().is_some_and(|o| {
        o.len() == 4 + usize::from(activity.is_some()) && o.contains_key("session_ref")
    }) && matches!(
        row["driver"].as_str(),
        Some("claude" | "agy" | "codex" | "grok")
    ) && match (row["state"].as_str(), row["source"].as_str()) {
        (Some("process"), Some("process")) => row["session_ref"].is_null(),
        (Some("live"), Some("claude_agents"))
        | (Some("history"), Some("history_file" | "agy_list" | "grok_list")) => {
            is_ref(&row["session_ref"])
        }
        _ => false,
    }
}

pub(super) fn apply(prior: &Value, delta: &Value) -> Option<Value> {
    let base = delta["base"].as_u64()?;
    let seq = delta["seq"].as_u64()?;
    let count = usize::try_from(delta["count"].as_u64()?).ok()?;
    let edits = delta["edits"].as_array()?;
    if !is_ref(&delta["boot_id"])
        || count > LIMIT
        || edits.len() > count
        || seq <= base
        || (prior["boot_id"] == delta["boot_id"]
            && prior["seq"].as_u64().is_some_and(|old| old >= seq))
    {
        return None;
    }
    let mut rows = if base == 0 {
        vec![]
    } else {
        if prior["seq"] != base || prior["boot_id"] != delta["boot_id"] || seq != base + 1 {
            return None;
        }
        prior["sessions"].as_array()?.clone()
    };
    rows.resize(count, Value::Null);
    for edit in edits {
        let pair = edit.as_array()?;
        *rows.get_mut(usize::try_from(pair.first()?.as_u64()?).ok()?)? = pair.get(1)?.clone();
    }
    if !rows.iter().all(valid) {
        return None;
    }
    let truncated = delta["truncated"].as_bool()?;
    let sampled_at = now().saturating_sub(delta["age"].as_u64()?);
    Some(
        json!({"boot_id":delta["boot_id"],"seq":seq,"sampled_at":sampled_at,"stale":false,"truncated":truncated,"sessions":rows}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    fn session(id: &str) -> Session {
        Session {
            driver: "claude".into(),
            id: id.into(),
            profile: Some("private-profile".into()),
            state: "live".into(),
            source: "claude_agents".into(),
            at: None,
        }
    }
    fn sample(seq: u64, ids: &[&str]) -> Value {
        snapshot(
            ids.iter().map(|id| session(id)).collect(),
            seq,
            &"e".repeat(32),
        )
    }
    #[test]
    fn explicit_activity_reaches_negotiated_peers_without_free_text() {
        let mut row = session("native-id");
        row.state = "waiting_approval".into();
        let sample = snapshot(vec![row], 1, &"b".repeat(32));
        let mut batch = changes(&Value::Null, &sample, 0).unwrap();
        let observed = apply(&Value::Null, &batch).unwrap();
        assert_eq!(observed["sessions"][0]["state"], "live");
        assert_eq!(observed["sessions"][0]["activity"], "waiting_approval");
        batch["edits"][0][1]["activity"] = json!("private output");
        assert!(apply(&Value::Null, &batch).is_none());
    }

    #[test]
    fn multiple_sessions_remain_distinct_without_exposing_ids() {
        let a = sample(1, &["raw-one", "raw-two"]);
        let b = sample(2, &["raw-two", "raw-one"]);
        assert_ne!(a["sessions"][0], a["sessions"][1]);
        assert_eq!(a["sessions"][0], b["sessions"][1]);
        assert!(!a.to_string().contains("raw-"));
        assert!(!a.to_string().contains("private-profile"));
    }
    #[test]
    fn process_only_never_establishes_session_identity() {
        let mut process = session("pid:100");
        process.state = "process".into();
        process.source = "process".into();
        let a = snapshot(vec![process], 1, &"c".repeat(32));
        assert!(a["sessions"][0]["session_ref"].is_null());
        assert!(!a.to_string().contains("pid:"));
    }
    #[test]
    fn deltas_shrink_and_skip_unchanged_rows() {
        let a = sample(1, &["a", "b", "c"]);
        let b = sample(2, &["a", "d"]);
        let delta = changes(&a, &b, 1).unwrap();
        assert_eq!(delta["edits"].as_array().unwrap().len(), 1);
        assert_eq!(apply(&a, &delta).unwrap()["sessions"], b["sessions"]);
        assert!(changes(&b, &b, 2).is_none());
    }
    #[test]
    fn gaps_require_baseline_and_replays_fail() {
        let a = sample(1, &["a"]);
        let b = sample(2, &["b"]);
        let c = sample(3, &["c"]);
        let delta = changes(&b, &c, 2).unwrap();
        assert!(apply(&a, &delta).is_none());
        assert!(apply(&c, &delta).is_none());
        let full = changes(&b, &c, 0).unwrap();
        assert_eq!(
            apply(&Value::Null, &full).unwrap()["sessions"],
            c["sessions"]
        );
    }
    #[test]
    fn extra_fields_and_unbounded_updates_are_rejected() {
        let a = sample(1, &["a"]);
        let mut delta = changes(&Value::Null, &a, 0).unwrap();
        delta["edits"][0][1]["prompt"] = json!("private");
        assert!(apply(&Value::Null, &delta).is_none());
        delta["count"] = json!(LIMIT + 1);
        delta["edits"] = json!([]);
        assert!(apply(&Value::Null, &delta).is_none());
    }
    #[test]
    fn readers_do_not_extend_registry_lifetime() {
        let read = Pairing::default().reader();
        assert_eq!(read(), json!([]));
    }
}
