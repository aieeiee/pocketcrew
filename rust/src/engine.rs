use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct Engine {
    jobs: Vec<Job>,
    workers: Vec<Worker>,
    decisions: Vec<Decision>,
}

#[derive(Debug, Copy, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Kind {
    Goal,
    Epic,
    Story,
    Task,
    Review,
}

#[derive(Debug, Copy, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Status {
    Open,
    Ready,
    Running,
    Reviewing,
    MergeReady,
    Decision,
    Done,
    Cancelled,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Job {
    id: u64,
    kind: Kind,
    title: String,
    parent: Option<u64>,
    deps: Vec<u64>,
    status: Status,
    worker: Option<String>,
    lease: u64,
    expires: u64,
    base: String,
    commit: String,
    reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Worker {
    id: String,
    machine: String,
    provider: String,
    remaining: u8,
    reserve: u8,
    reset: u64,
    seen: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Decision {
    id: u64,
    decision: String,
    reason: String,
    at: u64,
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum Command {
    Create {
        kind: Kind,
        title: String,
        parent: Option<u64>,
        #[serde(default)]
        deps: Vec<u64>,
    },
    Heartbeat {
        machine: String,
        provider: String,
        remaining: u8,
        reserve: u8,
        reset: u64,
    },
    Claim,
    Renew {
        id: u64,
        lease: u64,
    },
    Submit {
        id: u64,
        lease: u64,
        base: String,
        commit: String,
    },
    Review {
        id: u64,
        lease: u64,
        accept: bool,
        #[serde(default)]
        reason: String,
    },
    Decide {
        id: u64,
        decision: String,
        #[serde(default)]
        reason: String,
    },
}

fn index(id: u64) -> usize {
    id.wrapping_sub(1) as usize
}

impl Engine {
    fn job(&self, id: u64) -> Result<&Job, String> {
        self.jobs
            .get(index(id))
            .filter(|j| j.id == id)
            .ok_or_else(|| "unknown job".into())
    }

    fn leased(&mut self, id: u64, actor: &str, lease: u64, now: u64) -> Result<&mut Job, String> {
        let job = self.job(id)?;
        if job.status != Status::Running
            || job.worker.as_deref() != Some(actor)
            || job.lease != lease
            || job.expires <= now
        {
            return Err("invalid or expired lease".into());
        }
        Ok(&mut self.jobs[index(id)])
    }

    pub fn apply(&mut self, actor: &str, value: Value, now: u64) -> Result<Value, String> {
        let cmd: Command = serde_json::from_value(value).map_err(|e| e.to_string())?;
        let admin = matches!(cmd, Command::Create { .. } | Command::Decide { .. });
        if actor.trim().is_empty() || admin != (actor == "owner") {
            return Err("wrong role".into());
        }
        match cmd {
            Command::Create {
                kind,
                title,
                parent,
                deps,
            } => {
                let required = match kind {
                    Kind::Goal => None,
                    Kind::Epic => Some(Kind::Goal),
                    Kind::Story => Some(Kind::Epic),
                    Kind::Task => Some(Kind::Story),
                    Kind::Review => return Err("reviews are created by submit".into()),
                };
                if parent.map(|p| self.job(p).map(|j| j.kind)).transpose()? != required
                    || title.trim().is_empty()
                {
                    return Err("invalid hierarchy or title".into());
                }
                for &id in &deps {
                    if kind != Kind::Task || self.job(id)?.kind != Kind::Task {
                        return Err("dependencies must connect tasks".into());
                    }
                }
                let job = Job {
                    id: self.jobs.len() as u64 + 1,
                    kind,
                    title,
                    parent,
                    deps,
                    status: if kind == Kind::Task {
                        Status::Ready
                    } else {
                        Status::Open
                    },
                    worker: None,
                    lease: 0,
                    expires: 0,
                    base: String::new(),
                    commit: String::new(),
                    reason: String::new(),
                };
                self.jobs.push(job);
                Ok(json!(self.jobs.last()))
            }
            Command::Heartbeat {
                machine,
                provider,
                remaining,
                reserve,
                reset,
            } => {
                if machine.trim().is_empty()
                    || provider.trim().is_empty()
                    || remaining > 100
                    || reserve > 100
                {
                    return Err("invalid worker or quota".into());
                }
                let worker = Worker {
                    id: actor.to_owned(),
                    machine,
                    provider,
                    remaining,
                    reserve,
                    reset,
                    seen: now,
                };
                self.workers.retain(|w| w.id != actor);
                self.workers.push(worker);
                Ok(json!(self.workers.last()))
            }
            Command::Claim => {
                let w = self
                    .workers
                    .iter()
                    .find(|w| w.id == actor)
                    .ok_or("heartbeat required")?;
                if w.seen.saturating_add(120) <= now || w.reset <= now || w.remaining <= w.reserve {
                    return Err("quota exhausted, reserved or stale".into());
                }
                if self.jobs.iter().any(|j| {
                    j.status == Status::Running
                        && j.expires > now
                        && j.worker.as_deref() == Some(actor)
                }) {
                    return Err("worker already holds a lease".into());
                }
                let candidate = self.jobs.iter().position(|j| {
                    (j.status == Status::Ready || (j.status == Status::Running && j.expires <= now))
                        && j.deps
                            .iter()
                            .all(|id| self.job(*id).is_ok_and(|dep| dep.status == Status::Done))
                        && (j.kind != Kind::Review
                            || j.parent
                                .and_then(|id| self.job(id).ok())
                                .is_some_and(|task| task.worker.as_deref() != Some(actor)))
                });
                let Some(i) = candidate else {
                    return Ok(Value::Null);
                };
                let job = &mut self.jobs[i];
                job.status = Status::Running;
                job.worker = Some(actor.into());
                job.lease += 1;
                job.expires = now.saturating_add(300);
                Ok(json!(job))
            }
            Command::Renew { id, lease } => {
                let job = self.leased(id, actor, lease, now)?;
                job.expires = now.saturating_add(300);
                Ok(json!(job))
            }
            Command::Submit {
                id,
                lease,
                base,
                commit,
            } => {
                let hash = |s: &str| {
                    matches!(s.len(), 40 | 64) && s.bytes().all(|b| b.is_ascii_hexdigit())
                };
                if !hash(&base)
                    || !hash(&commit)
                    || base.len() != commit.len()
                    || base.eq_ignore_ascii_case(&commit)
                {
                    return Err("expected distinct full git hashes".into());
                }
                let review_id = self.jobs.len() as u64 + 1;
                let job = self.leased(id, actor, lease, now)?;
                if job.kind != Kind::Task {
                    return Err("expected a task".into());
                }
                job.status = Status::Reviewing;
                job.base = base.to_ascii_lowercase();
                job.commit = commit.to_ascii_lowercase();
                let review = Job {
                    id: review_id,
                    kind: Kind::Review,
                    parent: Some(id),
                    title: format!("Review {}", job.title),
                    status: Status::Ready,
                    deps: vec![],
                    worker: None,
                    lease: 0,
                    expires: 0,
                    base: job.base.clone(),
                    commit: job.commit.clone(),
                    reason: String::new(),
                };
                self.jobs.push(review);
                Ok(json!(self.jobs.last()))
            }
            Command::Review {
                id,
                lease,
                accept,
                reason,
            } => {
                let review = self.leased(id, actor, lease, now)?;
                if review.kind != Kind::Review {
                    return Err("expected review job".into());
                }
                let parent = review.parent.ok_or("review missing task")?;
                review.status = Status::Done;
                review.reason = reason.clone();
                let task = &mut self.jobs[index(parent)];
                task.status = if accept {
                    Status::MergeReady
                } else {
                    Status::Decision
                };
                task.reason = reason;
                Ok(json!(task))
            }
            Command::Decide {
                id,
                decision,
                reason,
            } => {
                if self.job(id)?.status != Status::Decision {
                    return Err("no pending decision".into());
                }
                let task = &mut self.jobs[index(id)];
                task.status = match decision.as_str() {
                    "retry" => Status::Ready,
                    "cancel" => Status::Cancelled,
                    _ => return Err("expected retry or cancel".into()),
                };
                self.decisions.push(Decision {
                    id,
                    decision,
                    reason,
                    at: now,
                });
                task.worker = None;
                task.reason.clear();
                task.base.clear();
                task.commit.clear();
                Ok(json!(task))
            }
        }
    }

    pub fn next_merge(&self) -> Option<(u64, String, String)> {
        self.jobs
            .iter()
            .find(|j| j.status == Status::MergeReady)
            .map(|j| (j.id, j.base.clone(), j.commit.clone()))
    }

    pub fn merged(&mut self, id: u64, result: Result<String, String>) {
        if let Some(job) = self
            .jobs
            .get_mut(index(id))
            .filter(|j| j.id == id && j.status == Status::MergeReady)
        {
            match result {
                Ok(sha) => {
                    job.status = Status::Done;
                    job.reason = sha;
                }
                Err(err) => {
                    job.status = Status::Decision;
                    job.reason = err;
                }
            }
        }
    }
}
