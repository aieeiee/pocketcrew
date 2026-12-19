use crate::{
    fleet::Key,
    order::{Order, Revision},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;
mod routing;

#[derive(Default, Clone, Serialize, Deserialize)]
pub struct Desk {
    #[serde(default)]
    revoked: std::collections::BTreeSet<String>,
    epoch: u64,
    lead: Option<Holder>,
    #[serde(default)]
    progress_renews_lead: bool,
    checkpoint: Option<Value>,
    tasks: Vec<Task>,
    #[serde(default)]
    inbox: crate::inbox::Inbox,
}

#[derive(Clone, Serialize, Deserialize)]
struct Holder {
    session: String,
    actor: String,
    expires: u64,
}

impl Holder {
    fn owns(&self, session: &str, actor: &str, now: u64) -> bool {
        self.expires > now && self.session == session && self.actor == actor
    }
}

#[derive(Clone, Copy, Serialize, Deserialize)]
enum Phase {
    Queued,
    Running,
    ReviewReady,
    Reviewing,
    GateReady,
    Landing,
    Blocked,
    Rejected,
    Done,
    Cancelled,
}

#[derive(Clone, Serialize, Deserialize)]
struct Task {
    id: u64,
    title: String,
    scope: String,
    acceptance: String,
    phase: Phase,
    worker: Option<String>,
    reviewer: Option<String>,
    lease: u64,
    holder: Option<Holder>,
    evidence: String,
    review_evidence: String,
    reason: String,
    #[serde(default)]
    updated_at: Option<u64>,
    #[serde(default)]
    waiting: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    order: Option<Order>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    assigned: Option<Key>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    assigned_identity: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    revision: Option<Revision>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    gate: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    prepared: Option<Prepared>,
}

#[derive(Clone, Serialize, Deserialize)]
struct Prepared {
    policy: String,
    evidence: String,
    commit: String,
}

impl Task {
    fn status(&self, now: u64) -> &'static str {
        if self.holder.as_ref().is_some_and(|h| h.expires <= now) {
            return "expired";
        }
        if self.waiting.as_deref() == Some("awaiting_worker") {
            return "assigned";
        }
        if self.waiting.as_deref() == Some("awaiting_peer") {
            return "dispatched";
        }
        match self.phase {
            Phase::Queued => "queued",
            Phase::Running => "running",
            Phase::ReviewReady => "review_ready",
            Phase::Reviewing => "reviewing",
            Phase::GateReady => "gate_ready",
            Phase::Landing => "landing",
            Phase::Blocked => "blocked",
            Phase::Rejected => "rejected",
            Phase::Done => "done",
            Phase::Cancelled => "cancelled",
        }
    }

    fn needs_decision(&self, now: u64) -> bool {
        matches!(self.status(now), "expired" | "blocked" | "rejected")
    }

    fn summary(&self, now: u64) -> Value {
        json!({"id":self.id, "title":self.title, "scope":self.scope, "status":self.status(now),
            "worker":self.worker, "reviewer":self.reviewer, "lease":self.lease,
            "expires":self.holder.as_ref().map(|h| h.expires),"managed":self.order.is_some(),
            "updated_at": self.updated_at, "reason":self.waiting,
            "commit":self.revision.as_ref().map(|r|&r.commit), "gate": self.gate,
            "recoverable": self.status(now)=="expired" && matches!(self.phase,Phase::Landing) && self.prepared.is_some()})
    }

    fn detail(&self, now: u64) -> Value {
        let mut out = self.summary(now);
        if let Some(branch) = self.revision.as_ref().and_then(|r| r.branch.as_ref()) {
            out["branch"] = json!(branch);
        }
        out["acceptance"] = json!(self.acceptance);
        out["lease"] = json!(self.lease);
        out["evidence"] = json!(self.evidence);
        out["review_evidence"] = json!(self.review_evidence);
        out["reason"] = self
            .waiting
            .as_ref()
            .map_or_else(|| json!(self.reason), |s| json!(s));
        if self.order.is_some() {
            out["order"] = json!(self.order);
            out["assigned"] = json!(self.assigned);
            out["revision"] = json!(self.revision);
        }
        out
    }
}

fn number(args: &Value, key: &str) -> Result<u64, String> {
    args[key]
        .as_u64()
        .ok_or_else(|| format!("missing or invalid {key}"))
}
fn field(args: &Value, key: &str) -> Result<String, String> {
    args[key]
        .as_str()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .ok_or_else(|| format!("missing or empty {key}"))
}

impl Desk {
    pub(crate) fn inbox_snapshot(&self) -> Value {
        self.inbox.snapshot()
    }

    // Wide reads omit output bodies. Ask for one task to retrieve its full deliverables.
    fn inbox_view(&self, args: &Value) -> Result<Value, String> {
        let mut view = self.inbox_snapshot();
        let filter = if args.get("id").is_some() {
            Some(number(args, "id")?)
        } else {
            None
        };
        for key in ["decisions", "requests", "outputs"] {
            if let Some(rows) = view[key].as_array_mut() {
                if let Some(id) = filter {
                    rows.retain(|v| v["id"] == id);
                } else if key == "outputs" {
                    for value in rows {
                        if let Some(row) = value.as_object_mut() {
                            row.remove("body");
                        }
                    }
                }
            }
        }
        Ok(view)
    }
    pub(crate) fn overview(&self, now: u64) -> Value {
        let tasks: Vec<_> = self.tasks.iter().map(|task| task.summary(now)).collect();
        json!({"lead":self.leader(now),"tasks":tasks})
    }

    fn leader(&self, now: u64) -> Value {
        json!({"epoch":self.epoch,"leader":self.lead.as_ref().map(|h|&h.actor),
            "expires":self.lead.as_ref().map(|h|h.expires),
            "active":self.lead.as_ref().is_some_and(|h|h.expires>now)})
    }

    fn takeover(&mut self, session: &str, next: Holder) -> Result<(), String> {
        self.epoch = self.epoch.checked_add(1).ok_or("epoch exhausted")?;
        if let Some(previous) = self.lead.replace(next)
            && previous.session != session
        {
            self.revoked.insert(previous.session);
        }
        Ok(())
    }

    fn task(&mut self, args: &Value) -> Result<&mut Task, String> {
        let id = number(args, "id")?;
        self.tasks
            .iter_mut()
            .find(|t| t.id == id)
            .ok_or_else(|| "unknown task".into())
    }
    pub(crate) fn delivery_pending(&mut self, id: u64, pending: bool) -> Result<(), String> {
        self.task(&json!({"id":id}))?.waiting = pending.then(|| "awaiting_peer".into());
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    pub fn apply(
        &mut self,
        session: &str,
        actor: &str,
        role: &str,
        now: u64,
        lease_secs: u64,
        tool: &str,
        args: &Value,
    ) -> Result<Value, String> {
        if actor.trim().is_empty()
            || session.is_empty()
            || !matches!(role, "lead" | "worker" | "owner" | "runner")
        {
            return Err("invalid identity".into());
        }
        let expires = now
            .checked_add(lease_secs)
            .filter(|e| *e > now)
            .ok_or("invalid lease duration")?;
        let holder = || Holder {
            session: session.into(),
            actor: actor.into(),
            expires,
        };
        match tool {
            "inbox" => return self.inbox_view(args),
            "output_request" | "decision_resolve" if role == "owner" => {
                self.task(args)?;
                return self.inbox.apply(tool, args, actor, role, now);
            }
            "decision_ask" | "output_submit" | "output_progress" if role == "worker" => {
                let t = self.task(args)?;
                let owns = t
                    .holder
                    .as_ref()
                    .is_some_and(|h| h.owns(session, actor, now));
                if t.order.is_some() || !owns || number(args, "lease")? != t.lease {
                    return Err("stale or expired task lease".into());
                }
                return self.inbox.apply(tool, args, actor, role, now);
            }
            "lead_sync" if role == "lead" => {
                if self.revoked.contains(session) {
                    return Err("connection superseded; start a new session".into());
                }
                let ours = self
                    .lead
                    .as_ref()
                    .is_some_and(|h| h.owns(session, actor, now));
                let active = self.lead.as_ref().is_some_and(|h| h.expires > now);
                let expired_owner =
                    !active && self.lead.as_ref().is_some_and(|h| h.session == session);
                if !active && !expired_owner {
                    self.takeover(session, holder())?;
                    self.progress_renews_lead = true;
                }
                let mut state =
                    self.apply(session, actor, role, now, lease_secs, "status", args)?;
                state["mine"] = json!((!active && !expired_owner) || ours);
                if expired_owner {
                    state["reacquire"] = json!("lead_acquire");
                }
                return Ok(state);
            }
            "status" => {
                let mut out = self.leader(now);
                let mut counts = BTreeMap::new();
                for task in &self.tasks {
                    *counts.entry(task.status(now)).or_insert(0usize) += 1;
                }
                let exceptions: Vec<_> = self
                    .tasks
                    .iter()
                    .filter(|t| t.needs_decision(now))
                    .take(5)
                    .map(|t| t.summary(now))
                    .collect();
                let inbox = self.inbox_snapshot();
                for (key, status) in [
                    ("decisions", &["open"][..]),
                    ("requests", &["requested", "received", "started"][..]),
                ] {
                    let pending: Vec<_> = inbox[key]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter(|row| row["status"].as_str().is_some_and(|s| status.contains(&s)))
                        .collect();
                    out[key] = json!({"count":pending.len(),"items":pending.iter().take(5).collect::<Vec<_>>()});
                }
                out["counts"] = json!(counts);
                out["exceptions"] = json!(exceptions);
                out["checkpoint"] = json!(self.checkpoint);
                return Ok(out);
            }
            "tasks" => {
                let start = if args.get("offset").is_some() {
                    number(args, "offset")?
                } else {
                    0
                };
                let offset = usize::try_from(start)
                    .unwrap_or(usize::MAX)
                    .min(self.tasks.len());
                let items: Vec<_> = self
                    .tasks
                    .iter()
                    .skip(offset)
                    .take(20)
                    .map(|t| t.summary(now))
                    .collect();
                let end = offset + items.len();
                return Ok(
                    json!({"items":items,"next_offset":(end<self.tasks.len()).then_some(end),"total":self.tasks.len()}),
                );
            }
            "task_get" => {
                let t = self.task(args)?;
                let mut out = t.detail(now);
                if role == "runner" {
                    out["assigned_identity"] = json!(t.assigned_identity);
                    out["prepared"] = json!(t.prepared);
                }
                return Ok(out);
            }
            "lead_acquire" if role == "lead" => {
                if self.revoked.contains(session) {
                    return Err(
                        "this connection was revoked; start a new authorized session".into(),
                    );
                }
                if number(args, "expected_epoch")? != self.epoch {
                    return Err("stale epoch".into());
                }
                if self.lead.as_ref().is_some_and(|h| h.expires > now) {
                    return Err("lead active".into());
                }
                self.takeover(session, holder())?;
                self.progress_renews_lead = false;
                return Ok(self.leader(now));
            }
            "owner_revoke" if role == "owner" => {
                field(args, "reason")?;
                if number(args, "expected_epoch")? != self.epoch {
                    return Err("stale epoch".into());
                }
                if self.lead.is_none() {
                    return Err("no lead to revoke".into());
                }
                self.epoch = self.epoch.checked_add(1).ok_or("epoch exhausted")?;
                if let Some(previous) = self.lead.take() {
                    self.revoked.insert(previous.session);
                }
                return Ok(self.leader(now));
            }
            "lead_renew" | "lead_release" | "checkpoint" | "task_add" | "dispatch" | "peer_job"
            | "task_decide" | "decision_ask" | "output_request" | "output_progress"
            | "output_submit"
                if role == "lead" =>
            {
                if number(args, "epoch")? != self.epoch
                    || !self
                        .lead
                        .as_ref()
                        .is_some_and(|h| h.owns(session, actor, now))
                {
                    return Err("stale or expired lead".into());
                }
            }
            "task_claim" | "task_renew" | "task_report" | "task_review" if role == "worker" => {}
            "run_wait" | "run_reconcile" | "run_prepare" | "run_gate" | "run_claim"
            | "run_report" | "run_review" | "run_finish" | "task_renew"
                if role == "runner" => {}
            _ => return Err("unknown tool or forbidden role".into()),
        }
        match tool {
            "peer_job" => Ok(Value::Null),
            "lead_release" | "lead_renew" => {
                self.lead = (tool == "lead_renew").then(holder);
                Ok(self.leader(now))
            }
            "checkpoint" => {
                let v = json!({"summary":field(args,"summary")?,"next":field(args,"next")?,"actor":actor,"epoch":self.epoch,"at":now});
                if self.checkpoint.as_ref().is_none_or(|previous| {
                    previous["epoch"] != v["epoch"]
                        || previous["summary"] != v["summary"]
                        || previous["next"] != v["next"]
                }) {
                    if self.progress_renews_lead {
                        self.lead = Some(holder());
                    }
                } else if let Some(previous) = &self.checkpoint {
                    return Ok(previous.clone());
                }
                self.checkpoint = Some(v.clone());
                Ok(v)
            }
            "decision_ask" | "output_request" | "output_progress" | "output_submit" => {
                self.task(args)?;
                self.inbox.apply(tool, args, actor, role, now)
            }
            "run_wait" => {
                let t = self.task(args)?;
                if t.order.is_none()
                    || number(args, "lease")? != t.lease
                    || t.status(now) != field(args, "status")?
                    || !matches!(
                        t.status(now),
                        "queued" | "review_ready" | "gate_ready" | "expired"
                    )
                {
                    return Err("attempt changed".into());
                }
                let reason = field(args, "reason")?;
                if t.waiting.as_ref() == Some(&reason) {
                    return Ok(Value::Null);
                }
                t.waiting = Some(reason);
                Ok(t.summary(now))
            }
            "task_add" | "dispatch" => {
                let order = (tool == "dispatch")
                    .then(|| Order::parse(args))
                    .transpose()?;
                let scope = field(args, "scope")?;
                if self.tasks.iter().any(|t| {
                    t.scope.eq_ignore_ascii_case(&scope)
                        && !matches!(t.phase, Phase::Done | Phase::Cancelled)
                }) {
                    return Err("scope already active".into());
                }
                let task = Task {
                    id: self.tasks.len() as u64 + 1,
                    title: field(args, "title")?,
                    scope,
                    acceptance: field(args, "acceptance")?,
                    phase: Phase::Queued,
                    worker: None,
                    reviewer: None,
                    lease: 0,
                    holder: None,
                    evidence: String::new(),
                    review_evidence: String::new(),
                    reason: String::new(),
                    updated_at: Some(now),
                    waiting: None,
                    order,
                    assigned: None,
                    assigned_identity: None,
                    revision: None,
                    gate: None,
                    prepared: None,
                };
                let out = task.detail(now);
                self.tasks.push(task);
                Ok(out)
            }
            "run_reconcile" => {
                let t = self.task(args)?;
                if !matches!(t.phase, Phase::Landing)
                    || t.status(now) != "expired"
                    || t.lease != number(args, "lease")?
                {
                    return Err("attempt changed".into());
                }
                let p = t.prepared.as_ref().ok_or("missing device proof")?;
                if p.policy != field(args, "policy")?
                    || p.commit != field(args, "commit")?
                    || t.revision.as_ref().is_none_or(|r| r.commit != p.commit)
                {
                    return Err(
                        "Git target or check configuration differs from the verified candidate"
                            .into(),
                    );
                }
                t.gate = Some(p.evidence.clone());
                t.waiting = None;
                t.updated_at = Some(now);
                t.phase = Phase::Done;
                t.holder = None;
                Ok(t.detail(now))
            }
            "run_gate" => {
                let task = self.task(args)?;
                if !matches!(task.phase, Phase::GateReady) || task.lease != number(args, "lease")? {
                    return Err("attempt changed".into());
                }
                task.lease = task.lease.checked_add(1).ok_or("lease exhausted")?;
                task.holder = Some(holder());
                task.phase = Phase::Landing;
                task.updated_at = Some(now);
                task.waiting = None;
                Ok(task.detail(now))
            }
            "run_claim" => {
                let id = number(args, "id")?;
                if let Some(candidate) = self
                    .tasks
                    .iter()
                    .find(|t| t.id == id && matches!(t.phase, Phase::Queued))
                    && let Some(order) = &candidate.order
                    && !order.paths.is_empty()
                    && self.tasks.iter().any(|other| {
                        other.id != id
                            && matches!(
                                other.phase,
                                Phase::Running
                                    | Phase::ReviewReady
                                    | Phase::Reviewing
                                    | Phase::GateReady
                                    | Phase::Landing
                            )
                            && (other.status(now) != "expired" || other.revision.is_some())
                            && other.order.as_ref().is_some_and(|active| {
                                active.paths.iter().any(|path| {
                                    order.paths.iter().any(|p| p.eq_ignore_ascii_case(path))
                                })
                            })
                    })
                {
                    return Err("path conflict".into());
                }
                let cap = args
                    .get("max_wip")
                    .map(|_| number(args, "max_wip"))
                    .transpose()?
                    .unwrap_or(8);
                if cap > 10_000 {
                    return Err("invalid max_wip".into());
                }
                if cap != 0
                    && self.tasks.iter().any(|t| {
                        t.id == id
                            && matches!(t.phase, Phase::Queued)
                            && t.order.as_ref().is_some_and(|o| !o.paths.is_empty())
                    })
                    && self
                        .tasks
                        .iter()
                        .filter(|t| {
                            !matches!(t.phase, Phase::Queued | Phase::Done | Phase::Cancelled)
                                && t.order.as_ref().is_some_and(|o| !o.paths.is_empty())
                                && (t.revision.is_some() || t.status(now) == "running")
                        })
                        .count()
                        >= cap as usize
                {
                    return Err("wip limit".into());
                }
                let task = self.task(args)?;
                let order = task.order.as_ref().ok_or("manual work item")?;
                if number(args, "lease")? != task.lease {
                    return Err("attempt changed".into());
                }
                let identity = field(args, "identity")?;
                let selected: Key = serde_json::from_value(args["key"].clone())
                    .map_err(|_| "missing reservation")?;
                let expected = match task.phase {
                    Phase::Queued => &order.worker,
                    Phase::ReviewReady => &order.reviewer,
                    _ => return Err("not ready".into()),
                };
                if expected
                    .as_ref()
                    .is_some_and(|k| !crate::fleet::same_slot(k, &selected))
                {
                    return Err("slot was not requested".into());
                }
                let lease = task.lease.checked_add(1).ok_or("lease exhausted")?;
                if matches!(task.phase, Phase::ReviewReady) {
                    if task.assigned_identity.as_ref() == Some(&identity)
                        || task.assigned.as_ref() == Some(&selected)
                        || task.worker.as_deref() == Some(actor)
                    {
                        return Err("review requires another worker".into());
                    }
                    task.reviewer = Some(actor.into());
                    task.phase = Phase::Reviewing;
                } else {
                    task.assigned = Some(selected);
                    task.assigned_identity = Some(identity);
                    task.worker = Some(actor.into());
                    task.phase = Phase::Running;
                }
                task.holder = Some(holder());
                task.lease = lease;
                task.waiting = None;
                task.updated_at = Some(now);
                Ok(task.detail(now))
            }
            "task_claim" => {
                if self.tasks.iter().any(|t| {
                    t.holder
                        .as_ref()
                        .is_some_and(|h| h.actor == actor && h.expires > now)
                }) {
                    return Err("worker already busy".into());
                }
                let review = self.tasks.iter().position(|t| {
                    t.order.is_none()
                        && t.assigned.is_none()
                        && matches!(t.phase, Phase::ReviewReady)
                        && t.worker.as_deref() != Some(actor)
                });
                let Some(i) = review.or_else(|| {
                    self.tasks
                        .iter()
                        .position(|t| t.order.is_none() && matches!(t.phase, Phase::Queued))
                }) else {
                    return Ok(Value::Null);
                };
                let task = &mut self.tasks[i];
                task.updated_at = Some(now);
                task.lease = task.lease.checked_add(1).ok_or("lease exhausted")?;
                task.holder = Some(holder());
                if review.is_some() {
                    task.reviewer = Some(actor.into());
                    task.phase = Phase::Reviewing;
                } else {
                    task.worker = Some(actor.into());
                    task.phase = Phase::Running;
                }
                Ok(task.detail(now))
            }
            "task_decide" => {
                let task = self.task(args)?;
                if number(args, "lease")? != task.lease {
                    return Err("decision belongs to a different task attempt".into());
                }
                let waiting = task.holder.is_none()
                    && matches!(
                        task.phase,
                        Phase::Queued | Phase::ReviewReady | Phase::GateReady
                    );
                if !(task.needs_decision(now) || waiting && args["decision"] == "cancel") {
                    return Err("task does not need a decision".into());
                }
                let reason = field(args, "reason")?;
                task.phase = match args["decision"].as_str() {
                    Some("cancel") => Phase::Cancelled,
                    Some("retry_review")
                        if matches!(task.phase, Phase::Blocked)
                            && task.order.is_some()
                            && task.revision.is_some()
                            && task.assigned_identity.is_some()
                            && task.gate.is_none()
                            && task.prepared.is_none()
                            && task.reviewer.is_some()
                            && !task.review_evidence.is_empty()
                            && task.review_evidence != "remote outcome unknown" =>
                    {
                        task.reviewer = None;
                        task.review_evidence.clear();
                        Phase::ReviewReady
                    }
                    Some("retry_gate")
                        if (matches!(task.phase, Phase::Blocked) && task.gate.is_some()
                            || matches!(task.phase, Phase::Landing))
                            && task.revision.is_some()
                            && task.reviewer.is_some()
                            && !task.review_evidence.is_empty() =>
                    {
                        task.gate = None;
                        task.prepared = None;
                        Phase::GateReady
                    }
                    Some("done") if task.order.is_none() => Phase::Done,
                    Some("retry") if matches!(task.phase, Phase::Landing) => {
                        return Err("Check the integration ref and use retry_gate for interrupted publication".into());
                    }
                    Some("retry") => {
                        task.prepared = None;
                        task.worker = None;
                        task.assigned = None;
                        task.assigned_identity = None;
                        task.revision = None;
                        task.gate = None;
                        task.reviewer = None;
                        task.evidence.clear();
                        task.review_evidence.clear();
                        Phase::Queued
                    }
                    _ => return Err("invalid decision".into()),
                };
                task.reason = reason;
                task.waiting = None;
                task.updated_at = Some(now);
                task.holder = None;
                Ok(task.detail(now))
            }
            _ => {
                let task = self.task(args)?;
                if task.waiting.as_deref() == Some("awaiting_worker") {
                    return Err("claim assignment first".into());
                }
                if number(args, "lease")? != task.lease
                    || !task
                        .holder
                        .as_ref()
                        .is_some_and(|h| h.owns(session, actor, now))
                {
                    return Err("stale or expired task lease".into());
                }
                match (tool, task.phase) {
                    ("task_renew", _) => task.holder = Some(holder()),
                    ("run_report", Phase::Running) => {
                        let evidence = field(args, "evidence")?;
                        let order = task.order.as_ref().ok_or("missing dispatch")?;
                        match args["outcome"].as_str() {
                            Some("ready") => {
                                let revision: Option<Revision> =
                                    serde_json::from_value(args["revision"].clone())
                                        .map_err(|_| "invalid revision")?;
                                if order.paths.is_empty() != revision.is_none() {
                                    return Err("missing or unexpected revision".into());
                                }
                                task.revision = revision;
                                task.phase = Phase::ReviewReady;
                            }
                            Some("blocked") => task.phase = Phase::Blocked,
                            _ => return Err("invalid outcome".into()),
                        }
                        task.evidence = evidence;
                        task.holder = None;
                    }
                    ("run_review", Phase::Reviewing) => {
                        task.review_evidence = field(args, "evidence")?;
                        task.phase = match args["outcome"].as_str() {
                            Some("accept") if task.revision.is_some() => Phase::Landing,
                            Some("accept") => Phase::Done,
                            Some("reject") => Phase::Rejected,
                            Some("blocked") => Phase::Blocked,
                            _ => return Err("invalid review result".into()),
                        };
                        task.holder = matches!(task.phase, Phase::Landing).then(holder);
                    }
                    ("run_prepare", Phase::Landing) => {
                        let commit = field(args, "commit")?;
                        if task.revision.as_ref().is_none_or(|r| r.commit != commit)
                            || task.prepared.is_some()
                        {
                            return Err("Device receipt does not match this candidate".into());
                        }
                        task.prepared = Some(Prepared {
                            commit,
                            policy: field(args, "policy")?,
                            evidence: field(args, "evidence")?,
                        });
                        task.holder = Some(holder());
                    }
                    ("run_finish", Phase::Landing) => {
                        let evidence = field(args, "evidence")?;
                        task.phase = if args["landed"].as_bool().ok_or("missing gate result")? {
                            if task
                                .prepared
                                .as_ref()
                                .is_none_or(|p| p.evidence != evidence)
                            {
                                return Err("missing matching device proof".into());
                            }
                            Phase::Done
                        } else {
                            Phase::Blocked
                        };
                        task.gate = Some(evidence);
                        task.holder = None;
                    }
                    ("task_report", Phase::Running) => {
                        let evidence = field(args, "evidence")?;
                        task.phase = match args["outcome"].as_str() {
                            Some("ready") => Phase::ReviewReady,
                            Some("blocked") => Phase::Blocked,
                            _ => return Err("invalid outcome".into()),
                        };
                        task.evidence = evidence;
                        task.holder = None;
                    }
                    ("task_review", Phase::Reviewing) => {
                        let accept = args["accept"].as_bool().ok_or("expected accept boolean")?;
                        task.review_evidence = field(args, "evidence")?;
                        task.phase = if accept { Phase::Done } else { Phase::Rejected };
                        task.holder = None;
                    }
                    _ => return Err("wrong stage".into()),
                }
                task.updated_at = Some(now);
                let detail = task.detail(now);
                if matches!(tool, "run_report" | "task_report")
                    && matches!(task.phase, Phase::ReviewReady)
                {
                    let id = task.id;
                    let mut text = task.evidence.clone();
                    if let Some(r) = &task.revision {
                        text.push_str(&format!("\n\nGit {}", r.commit));
                    }
                    if !crate::slots::looks_private(&text) {
                        self.inbox.record(id, &text, actor, now);
                    }
                }
                Ok(detail)
            }
        }
    }
}
