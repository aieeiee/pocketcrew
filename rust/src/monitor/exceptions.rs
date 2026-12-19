use super::*;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

fn sessions(out: &mut Vec<Value>, peer: &str, sample: &Value, at: u64) {
    if !sample.is_object() {
        out.push(json!({"kind":"observation_missing","peer":peer}));
        return;
    }
    if sample["stale"] != false
        || sample["sampled_at"]
            .as_u64()
            .and_then(|t| at.checked_sub(t))
            .is_none_or(|age| age > 150)
    {
        out.push(json!({"kind":"observation_stale","peer":peer}));
        return;
    }
    for row in sample["sessions"].as_array().into_iter().flatten() {
        if row["state"] == "live"
            && row["session_ref"].is_string()
            && matches!(
                row["activity"].as_str(),
                Some("blocked" | "waiting_approval" | "waiting_input")
            )
        {
            out.push(json!({"kind":row["activity"],"peer":peer,"session_ref":row["session_ref"],"driver":row["driver"],"source":row["source"]}));
        }
    }
    if sample["truncated"] == true {
        out.push(json!({"kind":"observation_truncated","peer":peer}));
    }
}

fn active(state: &Value, at: u64) -> Vec<Value> {
    let mut out = Vec::new();
    sessions(&mut out, "local", &state["local"], at);
    if state["stale"] == true {
        out.push(json!({"kind":"peer_monitor_stale"}));
    } else {
        for peer in state["peers"].as_array().into_iter().flatten() {
            let Some(id) = peer["id"].as_str() else {
                continue;
            };
            if peer["online"] != true {
                out.push(json!({"kind":"peer_offline","peer":id}));
            } else if peer["role"] == "lead" {
                sessions(&mut out, id, &peer["observation"], at);
            }
        }
    }
    if state["accounts_stale"] == true {
        out.push(json!({"kind":"accounts_stale"}));
    } else {
        for account in state["accounts"].as_array().into_iter().flatten() {
            if account["usage"] == "limited" && account["slot"].is_object() {
                out.push(json!({"kind":"quota_limited","slot":account["slot"]}));
            }
        }
    }
    for route in state["guardian_routes"].as_array().into_iter().flatten() {
        let kind = if route["stale"] == true {
            "guardian_stale"
        } else if route["usage"] == "limited" {
            "quota_limited"
        } else {
            continue;
        };
        out.push(json!({"kind":kind,"peer":route["peer"],"runtime":route["runtime"],"slot":{"provider":route["provider"],"number":route["number"]}}));
    }
    out
}

fn page(state: &mut Value, rows: Vec<Value>, args: &Value) -> Result<(), String> {
    let limit = match args.get("limit") {
        None => 24,
        Some(value) => value
            .as_u64()
            .filter(|n| (1..=64).contains(n))
            .ok_or("invalid limit")? as usize,
    };
    let mut unique = BTreeMap::new();
    for mut row in rows {
        let id = format!("{:x}", Sha256::digest(row.to_string().as_bytes()))[..24].to_owned();
        row["id"] = json!(id);
        unique.insert(id, row);
    }
    let digest = format!(
        "{:x}",
        Sha256::digest(unique.keys().cloned().collect::<String>().as_bytes())
    );
    let revision = &digest[..24];
    let mut start = 0;
    if let Some(after) = args.get("after") {
        let (prior, idx) = after
            .as_str()
            .and_then(|v| v.split_once(':'))
            .ok_or("invalid cursor")?;
        let offset = idx.parse::<usize>().map_err(|_| "invalid cursor")?;
        if prior == revision && offset <= unique.len() {
            start = offset;
        } else {
            state["cursor_reset"] = json!(true);
        }
    }
    let total = unique.len();
    let end = start.saturating_add(limit).min(total);
    state["exception_count"] = json!(total);
    state["exceptions"] = json!(
        unique
            .into_values()
            .skip(start)
            .take(limit)
            .collect::<Vec<_>>()
    );
    state["next_cursor"] = json!(format!("{revision}:{end}"));
    state["has_more"] = json!(end < total);
    Ok(())
}

pub fn observe(path: &Path, args: &Value) -> Result<Value, String> {
    let mut state = snapshot(path);
    let rows = active(&state, now());
    page(&mut state, rows, args)?;
    Ok(slim_summary(state))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stale_idle_and_process_never_prove_blockage() {
        let mut sample = json!({"stale":false,"sampled_at":100,"sessions":[
            {"state":"live","activity":"idle","session_ref":"a"},
            {"state":"process","activity":"blocked"},
            {"state":"live","activity":"waiting_approval","session_ref":"b","source":"claude_agents","driver":"claude","output":"private"}]});
        let mut rows = vec![];
        sessions(&mut rows, "local", &sample, 120);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["kind"], "waiting_approval");
        assert!(!rows[0].to_string().contains("private"));
        sample["stale"] = json!(true);
        rows.clear();
        sessions(&mut rows, "local", &sample, 120);
        assert_eq!(
            rows,
            vec![json!({"kind":"observation_stale","peer":"local"})]
        );
    }
    #[test]
    fn stale_owner_does_not_mean_disconnected_peers() {
        let state = json!({"stale":true,"peers":[{"id":"a","online":false}],"accounts_stale":true,"accounts":[{"usage":"limited","slot":{"number":1}}]});
        let rows = active(&state, 100);
        assert!(
            !rows
                .iter()
                .any(|r| r["kind"] == "quota_limited" || r["kind"] == "peer_offline")
        );
    }
    #[test]
    fn fresh_quota_exceptions_are_scoped_to_the_reporting_route() {
        let state = json!({"local":{"sampled_at":100,"stale":false},"stale":false,
            "accounts_stale":false,"accounts":[{"slot":{"provider":"AGY","number":1},"usage":"unknown"}],
            "guardian_routes":[{"provider":"google","number":1,"peer":"a","runtime":"hermes","usage":"limited","stale":false},
            {"provider":"google","number":1,"peer":"b","runtime":"hermes","usage":"limited","stale":true}]});
        let rows = active(&state, 100);
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0]["kind"], "quota_limited");
        assert_eq!(rows[0]["peer"], "a");
        assert_eq!(rows[1]["kind"], "guardian_stale");
    }

    #[test]
    fn stable_pages_coalesce_and_resync() {
        let mut state = json!({});
        let a = json!({"kind":"peer_offline","peer":"a"});
        let b = json!({"kind":"peer_offline","peer":"b"});
        let rows = vec![a.clone(), b, a.clone()];
        page(&mut state, rows.clone(), &json!({"limit":1})).unwrap();
        assert_eq!(state["exception_count"], 2);
        let args = json!({"after":state["next_cursor"]});
        let first = state["exceptions"][0]["id"].clone();
        page(&mut state, rows, &args).unwrap();
        assert_ne!(state["exceptions"][0]["id"], first);
        page(&mut state, vec![a], &args).unwrap();
        assert_eq!(state["cursor_reset"], true);
        assert!(page(&mut state, vec![], &json!({"limit":65})).is_err());
    }
}
