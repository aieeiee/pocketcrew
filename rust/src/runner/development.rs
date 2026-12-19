use super::*;
use crate::{
    distribution::{candidates, error},
    peer_jobs::{self, Delivery},
};
use rusqlite::{TransactionBehavior, params};
use std::time::Instant;

impl Policy {
    pub fn development(file: &Path, root: &Path) -> Result<Self, String> {
        use sha2::{Digest, Sha256};
        let file = file
            .canonicalize()
            .map_err(|_| "missing development policy")?;
        let root = root.canonicalize().map_err(|_| "missing project")?;
        if file.starts_with(&root) {
            return Err("keep development policy outside workspaces".into());
        }
        let mut policy = Self::load(Some(&file))?;
        let repo = policy
            .repository
            .as_ref()
            .ok_or("development requires a repository")?
            .canonicalize()
            .map_err(|_| "repository unavailable")?;
        if !repo.starts_with(&root)
            || !repo.join(".git").exists()
            || policy.peers.len() < 2
            || policy
                .peers
                .iter()
                .any(|p| p.len() != 32 || !p.bytes().all(|v| v.is_ascii_hexdigit()))
            || policy
                .peers
                .iter()
                .collect::<std::collections::HashSet<_>>()
                .len()
                != policy.peers.len()
        {
            return Err(
                "select a project repository and at least two distinct approved peer IDs".into(),
            );
        }
        policy.repository = Some(repo);
        let encoded = serde_json::to_vec(&policy).map_err(|_| "invalid development policy")?;
        policy.development = Some(format!("{:x}", Sha256::digest(encoded)));
        Ok(policy)
    }

    pub fn submit(&self, journal: &mut Journal, args: &Value) -> Result<Value, String> {
        let mut input = args.clone();
        let order = Order::parse(args)?;
        if order.paths.is_empty() || !self.permits(&order) {
            return Err("select allowed project files".into());
        }
        input["development"] = json!(self.development.as_ref().ok_or("development not enabled")?);
        journal.call("dispatch", &input)
    }
}

struct Target<'a> {
    registry: &'a Path,
    peer: &'a str,
    id: u64,
    key: Key,
    timeout: u64,
}

impl Target<'_> {
    fn ask(&self, prompt: String) -> Result<String, String> {
        if prompt.len() > 8192 || crate::slots::looks_private(&prompt) {
            return Err("remote development input exceeds text policy".into());
        }
        let mut db = peer_jobs::open(self.registry).map_err(error)?;
        let tx = db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(error)?;
        let at = now();
        let (device,slot,session,identity,driver):(String,i64,String,String,String)=tx.query_row(
            "SELECT s.device,s.slot,s.session,o.identity,b.driver FROM worker_seats s JOIN account_devices d ON s.device=d.device
            JOIN account_bindings b ON b.device=d.device AND b.slot=s.slot JOIN slots k ON k.seq=s.slot
            JOIN observed_logins o ON o.slot=s.slot WHERE d.peer=? AND s.task=? AND s.expires>? AND k.provider=? AND k.number=? AND b.profile='default' AND b.state='in' AND b.checked BETWEEN ? AND ?",
            params![self.peer,self.id,at,self.key.provider,self.key.number,at.saturating_sub(1200),at],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?,r.get(4)?))).map_err(error)?;
        if !matches!(driver.as_str(), "agy" | "codex")
            || !candidates(&tx, at, Some(&session))?
                .iter()
                .any(|p| p.device == device && p.slot == Some(slot) && p.reasons.is_empty())
        {
            return Err("remote worker no longer eligible".into());
        }
        let job: String = tx
            .query_row("SELECT lower(hex(randomblob(16)))", [], |r| r.get(0))
            .map_err(error)?;
        let envelope = Delivery {
            text: prompt,
            binding: peer_jobs::binding(&job, &identity),
            until: at + self.timeout.min(90),
        };
        tx.execute(
            "INSERT INTO peer_outbox(id,peer,driver,prompt,state) VALUES(?,?,?,?,'queued')",
            params![
                job,
                self.peer,
                format!("relay_{driver}"),
                serde_json::to_string(&envelope).map_err(|_| "invalid delivery")?
            ],
        )
        .map_err(error)?;
        tx.commit().map_err(error)?;
        let stop = Instant::now() + Duration::from_secs(self.timeout);
        loop {
            let (state, output): (String, String) = db
                .query_row(
                    "SELECT state,output FROM peer_outbox WHERE peer=? AND id=?",
                    params![self.peer, job],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .map_err(|_| "remote outcome unknown")?;
            match state.as_str() {
                "done" => return Ok(output),
                "failed" if output != "outcome_unknown" => {
                    return Err("remote worker failed".into());
                }
                "queued" | "running" if Instant::now() < stop => {
                    thread::sleep(Duration::from_millis(500))
                }
                _ => return Err("remote outcome unknown".into()),
            }
        }
    }
}

pub(super) fn execute_peer(
    db: &Path,
    slots: &Path,
    policy: &Policy,
    prior: &Value,
    order: &Order,
) -> Result<Option<Value>, String> {
    let pool = crate::distribution::pool(slots, db, None)?;
    for pair in pool["pairs"].as_array().into_iter().flatten() {
        if pair["remaining_percent"].as_u64().unwrap_or(0) <= policy.reserve_percent as u64 {
            continue;
        }
        let key: Key =
            serde_json::from_value(pair["account"].clone()).map_err(|_| "missing eligible key")?;
        if !policy.includes(&key) || prior["assigned"] == pair["account"] {
            continue;
        }
        for ready in pool["ready"].as_array().into_iter().flatten() {
            if ready["account"] != pair["account"]
                || ready["device"] != pair["device"]
                || ready["actor"] == prior["worker"]
            {
                continue;
            }
            let Some(actor) = ready["actor"].as_str() else {
                continue;
            };
            let Some(peer) = actor
                .strip_prefix("remote_")
                .filter(|v| policy.peers.iter().any(|p| p == v))
            else {
                continue;
            };
            let mut journal = Journal::runner(db, actor, policy.ttl())?;
            let task=journal.record_result(Some(slots),"run_claim",json!({"id":prior["id"],"lease":prior["lease"],"key":key,"peer":peer,"max_wip":policy.max_wip}))?;
            let target = Target {
                registry: slots,
                peer,
                id: task["id"].as_u64().ok_or("missing id")?,
                key,
                timeout: policy.timeout,
            };
            let result = complete(journal, policy, task, order, Some(slots), |prompt| {
                target.ask(prompt)
            })?;
            return Ok(Some(
                json!({"id":result["id"],"status":result["status"],"commit":result["commit"],"branch":result["branch"],"gate":result["gate"]}),
            ));
        }
    }
    Ok(None)
}
