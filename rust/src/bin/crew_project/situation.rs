use super::{absolute, capture_with_timeout, control};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::Read,
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};

pub const TOOLS: &[(&str, &str)] = &[
    (
        "project_status",
        "Refresh project summary, gaps and next action. Does not acquire a lead lease.",
    ),
    (
        "project_work",
        "Read task, worker, session, branch and progress evidence. No transcripts.",
    ),
    (
        "project_git",
        "Read candidate, branch backlog and worktree relationships.",
    ),
    (
        "project_evidence",
        "Read build, test, review and deployment evidence with revision checks.",
    ),
    (
        "project_goals",
        "Read goals, decision history and uncovered requirements.",
    ),
    (
        "project_handoff",
        "Rebuild the next lead's handoff from current sources without writing a checkpoint.",
    ),
];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Source {
    root: PathBuf,
    program: PathBuf,
    args: Vec<String>,
    project: Id,
    ttl: u64,
}

#[derive(Deserialize, Serialize, Clone, Ord, PartialOrd, PartialEq, Eq)]
#[serde(try_from = "String")]
struct Id(String);
impl TryFrom<String> for Id {
    type Error = &'static str;
    fn try_from(s: String) -> Result<Self, Self::Error> {
        if s.is_empty()
            || s.len() > 96
            || !s
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
        {
            return Err("invalid identifier");
        }
        Ok(Self(s))
    }
}

#[derive(Serialize, Deserialize)]
struct Repo {
    head: Id,
    tree: Id,
    branch: Option<Id>,
    tracked_dirty: bool,
    untracked: Option<u64>,
    branches: u64,
    unmerged: u64,
    aged_unmerged: u64,
    worktrees: u64,
    detached: u64,
    prunable: u64,
    backlog: Vec<Branch>,
}
#[derive(Serialize, Deserialize)]
struct Branch {
    id: Id,
    tip: Id,
    at: u64,
    checked_out: bool,
}
#[derive(Deserialize)]
struct Job {
    id: Id,
    #[serde(default)]
    session_run: bool,
    worker: Option<Id>,
    session: Option<Id>,
    state: Id,
    at: u64,
    progress_at: Option<u64>,
    branch: Option<Id>,
    receipt: Option<Id>,
}
#[derive(Deserialize, Serialize)]
struct Proof {
    id: Id,
    kind: Id,
    head: Option<Id>,
    tree: Option<Id>,
    target: Option<Id>,
    result: Id,
    at: u64,
    artifact: Option<Id>,
}
#[derive(Deserialize, Serialize)]
struct Requirement {
    id: Id,
    kind: Id,
    target: Id,
}
#[derive(Deserialize, Serialize)]
struct Goal {
    id: Id,
    #[serde(default)]
    requires: Vec<Id>,
}
#[derive(Deserialize, Serialize)]
struct Decision {
    id: Id,
    at: u64,
    state: Id,
    goal: Option<Id>,
    supersedes: Option<Id>,
}
#[derive(Deserialize, Serialize)]
struct Gate {
    head: Id,
    at: u64,
    target: Id,
    blocks: Vec<Id>,
    mismatch: Vec<Id>,
    notices: Vec<Id>,
}
#[derive(Deserialize)]
struct History {
    threads: u64,
    last_states: BTreeMap<Id, u64>,
    latest_at: u64,
}
#[derive(Deserialize)]
struct Snapshot {
    project: Id,
    session_history: Option<History>,
    at: u64,
    repo: Option<Repo>,
    local: Option<Repo>,
    gate: Option<Gate>,
    board_head: Option<Id>,
    board_at: Option<u64>,
    ledger_at: Option<u64>,
    ledger_count: Option<u64>,
    jobs: Vec<Job>,
    proofs: Vec<Proof>,
    required: Vec<Requirement>,
    goals: Vec<Goal>,
    decisions: Vec<Decision>,
    gaps: Vec<Id>,
    decision_count: Option<u64>,
    goal_revision: Option<Id>,
    decision_revision: Option<Id>,
}

fn fresh(now: u64, at: u64, ttl: u64) -> bool {
    now.checked_sub(at).is_some_and(|age| age <= ttl)
}
fn hash(id: &Id) -> bool {
    matches!(id.0.len(), 40 | 64) && id.0.bytes().all(|b| b.is_ascii_hexdigit())
}
fn unique<'a>(ids: impl Iterator<Item = &'a Id>) -> bool {
    let mut seen = BTreeSet::new();
    ids.into_iter().all(|id| seen.insert(id))
}

impl Source {
    pub fn find(config: &Path, cwd: &Path) -> Option<Self> {
        let config = absolute(config).ok()?;
        let path = config.with_file_name("project-sources.json");
        if path.is_symlink() || !path.is_file() {
            return None;
        }
        let sources: Vec<Self> =
            serde_json::from_reader(fs::File::open(path).ok()?.take(65537)).ok()?;
        let cwd = absolute(cwd).ok()?;
        let mut matching = sources
            .into_iter()
            .filter(|s| absolute(&s.root).is_ok_and(|r| r == cwd));
        let s = matching.next()?;
        if matching.next().is_some() || !(1..=86400).contains(&s.ttl) || !s.program.is_absolute() {
            return None;
        }
        Some(s)
    }

    pub fn report(&self, tool: &str) -> Result<Value, String> {
        let mut cmd = Command::new(&self.program);
        cmd.args(&self.args)
            .current_dir(self.program.parent().ok_or("invalid adapter")?)
            .env_clear();
        for key in [
            "SystemRoot",
            "ProgramData",
            "SystemDrive",
            "PATHEXT",
            "HOMEDRIVE",
            "HOMEPATH",
            "WINDIR",
            "TEMP",
            "TMP",
            "HOME",
            "USERPROFILE",
            "LOCALAPPDATA",
            "APPDATA",
            "PATH",
            "SSH_AUTH_SOCK",
            "LANG",
        ] {
            if let Some(s) = std::env::var_os(key) {
                cmd.env(key, s);
            }
        }
        let snapshot = capture_with_timeout(cmd, Duration::from_secs(25))
            .and_then(|bytes| serde_json::from_slice::<Snapshot>(&bytes).ok());
        let now = control::now();
        let unavailable = || json!({"project":self.project,"checked_at":now,"state":"UNKNOWN","execution":false,"release":false,"gaps":["source_unavailable_or_invalid"]});
        Ok(snapshot
            .and_then(|s| self.evaluate(s, tool, now))
            .unwrap_or_else(unavailable))
    }

    fn evaluate(&self, s: Snapshot, tool: &str, now: u64) -> Option<Value> {
        if s.project != self.project
            || !fresh(now, s.at, self.ttl.min(120))
            || !unique(s.jobs.iter().map(|j| &j.id))
            || !unique(s.proofs.iter().map(|p| &p.id))
            || !unique(s.required.iter().map(|p| &p.id))
            || !unique(s.goals.iter().map(|g| &g.id))
            || !unique(s.decisions.iter().map(|d| &d.id))
            || s.jobs.len() > 2048
            || s.proofs.len() > 512
            || s.goals.len() > 512
            || s.decisions.len() > 1024
            || s.repo.iter().chain(s.local.iter()).any(|r| {
                !hash(&r.head)
                    || !hash(&r.tree)
                    || r.unmerged > r.branches
                    || r.aged_unmerged > r.unmerged
                    || r.backlog.len() > 64
            })
        {
            return None;
        }
        let mut gaps: BTreeSet<&str> = s.gaps.iter().map(|g| g.0.as_str()).collect();
        let history=s.session_history.as_ref().map(|h| {
            let recent=fresh(now,h.latest_at,self.ttl);
            if !recent {gaps.insert("session_history_stale");}
            json!({"threads":h.threads,"last_states":h.last_states,"latest_at":h.latest_at,"fresh":recent})
        });
        let repo = s.repo.as_ref();
        let head = repo.map(|r| &r.head);
        if repo.is_none() {
            gaps.insert("candidate_unavailable");
        }
        if repo.is_some_and(|r| r.tracked_dirty || r.untracked != Some(0)) {
            gaps.insert("candidate_not_clean_or_incomplete");
        }
        let board_match = s
            .board_head
            .as_ref()
            .and_then(|b| head.map(|h| b.0.len() >= 8 && h.0.starts_with(&b.0)));
        if board_match == Some(false) {
            gaps.insert("board_head_mismatch");
        }
        if s.board_at.is_some_and(|t| !fresh(now, t, self.ttl)) {
            gaps.insert("board_stale");
        }
        if s.local
            .as_ref()
            .zip(head)
            .is_some_and(|(l, h)| &l.head != h)
        {
            gaps.insert("local_not_candidate");
        }
        let gate = s
            .gate
            .as_ref()
            .filter(|g| Some(&g.head) == head && fresh(now, g.at, self.ttl));
        if gate.is_none() {
            gaps.insert("gate_missing_stale_or_wrong_head");
        }
        let ledger_fresh = s.ledger_at.is_some_and(|at| fresh(now, at, self.ttl));
        if !ledger_fresh && s.ledger_count.is_some() {
            gaps.insert("stale_ledger");
        }
        let mut progress = BTreeMap::new();
        let mut work = vec![];
        for j in &s.jobs {
            let current = fresh(now, j.at, self.ttl);
            if j.session_run || j.worker.is_none() || j.session.is_none() {
                gaps.insert("task_ownership_or_outcome_unconfirmed");
            }
            let status = match j.state.0.as_str() {
                "completed" if j.session_run && j.at <= now && j.receipt.is_some() => {
                    "run_completed"
                }
                "running"
                    if current
                        && j.progress_at
                            .is_some_and(|t| t <= j.at && fresh(now, t, self.ttl)) =>
                {
                    "running"
                }
                "running" if current && j.progress_at.is_some_and(|t| t <= j.at) => "stalled",
                "waiting" | "blocked" | "queued" if current => j.state.0.as_str(),
                "completed" | "cancelled" | "failed" | "interrupted"
                    if j.at <= now && j.receipt.is_some() =>
                {
                    j.state.0.as_str()
                }
                _ => "unknown",
            };
            *progress.entry(status).or_insert(0usize) += 1;
            let linked = j.branch.as_ref().and_then(|b| {
                repo.and_then(|r| {
                    (r.backlog.iter().any(|a| &a.id == b) || r.branch.as_ref() == Some(b))
                        .then_some(true)
                })
            });
            work.push(json!({"id":j.id,"worker":j.worker,"session":j.session,"session_run":j.session_run,"state":status,"last_report":j.state,"at":j.at,"fresh":current,"progress_at":j.progress_at,"branch":j.branch,"branch_observed":linked,"receipt":j.receipt}));
        }
        if s.jobs.is_empty() || progress.contains_key("unknown") {
            gaps.insert("work_unconfirmed");
        }
        let mut passed = BTreeSet::new();
        let mut evidence = vec![];
        for p in &s.proofs {
            let aligned = repo.is_some_and(|r| {
                p.head.as_ref() == Some(&r.head) && p.tree.as_ref() == Some(&r.tree)
            });
            let current = fresh(now, p.at, self.ttl);
            let valid = aligned
                && current
                && p.result.0 == "pass"
                && p.artifact.as_ref().is_some_and(hash)
                && repo.is_some_and(|r| !r.tracked_dirty && r.untracked == Some(0))
                && s.required.iter().any(|req| {
                    req.id == p.id && req.kind == p.kind && Some(&req.target) == p.target.as_ref()
                });
            if valid {
                passed.insert(&p.id);
            }
            let head_match = p.head.as_ref().zip(head).map(|(a, b)| a == b);
            let prefix_match = p
                .head
                .as_ref()
                .zip(head)
                .map(|(a, b)| a.0.len() >= 8 && b.0.starts_with(&a.0));
            evidence.push(json!({"record":p,"head_match":head_match,"prefix_match":prefix_match,"head_tree_match":aligned,"fresh":current,"accepted":valid}));
        }
        let missing: Vec<_> = s
            .required
            .iter()
            .filter(|i| !passed.contains(&i.id))
            .map(|i| &i.id)
            .collect();
        if s.required.is_empty() || !missing.is_empty() {
            gaps.insert("proof_incomplete");
        }
        let mut goals = vec![];
        let mut uncovered = 0;
        for g in &s.goals {
            let covered = !g.requires.is_empty() && g.requires.iter().all(|i| passed.contains(i));
            if !covered {
                uncovered += 1;
            }
            goals.push(json!({"id":g.id,"requires":g.requires,"verified":covered}));
        }
        if s.goals.is_empty() || uncovered > 0 {
            gaps.insert("goals_unverified");
        }
        let mut replaced = BTreeSet::new();
        for d in &s.decisions {
            if d.goal
                .as_ref()
                .is_some_and(|k| !s.goals.iter().any(|g| &g.id == k))
            {
                gaps.insert("unknown_decision_goal");
            }
            if let Some(old) = &d.supersedes {
                if d.state.0 == "approved"
                    && d.at <= now
                    && s.decisions.iter().any(|before| {
                        before.id == *old && before.at < d.at && before.goal == d.goal
                    })
                {
                    replaced.insert(old);
                } else {
                    gaps.insert("decision_conflict");
                }
            }
        }
        let active: Vec<_> = s
            .decisions
            .iter()
            .filter(|d| !replaced.contains(&d.id))
            .collect();
        if active.is_empty()
            || active
                .iter()
                .any(|d| d.at > now || !matches!(d.state.0.as_str(), "approved" | "rejected"))
        {
            gaps.insert("decision_review");
        }
        let blocked = gate.is_some_and(|g| !g.blocks.is_empty() || !g.mismatch.is_empty())
            || s.proofs.iter().any(|p| {
                p.result.0 == "fail" && p.head.as_ref() == head && fresh(now, p.at, self.ttl)
            })
            || progress.contains_key("blocked")
            || progress.contains_key("stalled")
            || progress.contains_key("failed")
            || progress.contains_key("interrupted")
            || active
                .iter()
                .any(|d| matches!(d.state.0.as_str(), "hold" | "rejected") && d.at <= now);
        let state = if blocked {
            "HOLD"
        } else if !gaps.is_empty() {
            "UNKNOWN"
        } else {
            "REVIEW"
        };
        let next = if repo.is_none() {
            "restore_candidate_source"
        } else if active.iter().any(|d| d.state.0 == "hold") {
            "reconcile_owner_hold"
        } else if gate.is_none() {
            "recheck_gate"
        } else if blocked {
            "review_blockers"
        } else if !missing.is_empty() {
            "collect_current_proofs"
        } else if !gaps.is_empty() {
            "reconcile_gaps"
        } else {
            "independent_review"
        };
        let body = match tool {
            "project_work" => {
                json!({"rows":work.iter().take(128).collect::<Vec<_>>(),"counts":progress,"total":work.len(),"session_history":history,"ledger_at":s.ledger_at,"ledger_fresh":ledger_fresh,"ledger_count":s.ledger_count})
            }
            "project_git" => {
                json!({"candidate":repo,"local":s.local,"board_head":s.board_head,"board_at":s.board_at,"board_match":board_match})
            }
            "project_evidence" => {
                json!({"gate":gate,"proofs":evidence,"missing":missing,"required":s.required})
            }
            "project_goals" => {
                json!({"goals":goals,"decision_count":s.decision_count,"active":active,"superseded":replaced,"goal_revision":s.goal_revision,"decision_revision":s.decision_revision})
            }
            _ => {
                json!({"tree":repo.map(|r|&r.tree),"board_match":board_match,"unmerged":repo.map(|r|r.unmerged),"worktrees":repo.map(|r|r.worktrees),"work":progress,"stale_ledger_rows":if ledger_fresh{None}else{s.ledger_count},"gate":gate,"missing":missing,"goals":goals.len(),"unverified_goals":uncovered,"decisions":s.decision_count,"latest_decision":active.iter().max_by_key(|d|d.at),"next":next})
            }
        };
        let mut result = json!({"project":s.project,"checked_at":now,"observed_at":s.at,"head":head,"state":state,"gaps":gaps,"execution":false,"release":false,"data":body});
        if matches!(tool, "project_status" | "project_handoff") {
            result["data"]["session_history"] = json!(history);
            result["data"]["missing_count"] = json!(missing.len());
            result["data"]["missing"] = json!(missing.iter().take(8).collect::<Vec<_>>());
            result["data"]["observations"]=json!(s.proofs.iter().filter(|p|matches!(p.kind.0.as_str(),"deployment"|"source_tag")).take(12).map(|p|json!({"id":p.id,"target":p.target,"result":p.result,"head":p.head,"at":p.at})).collect::<Vec<_>>());
        }
        if tool == "project_handoff" {
            result["handoff"] = json!({"priority":next,"verify_before_resume":["project_work","project_evidence","project_goals"],"goal_revision":s.goal_revision,"decision_revision":s.decision_revision,"last_reports":work.iter().take(12).collect::<Vec<_>>(),"prior_board":s.board_head,"recheck_on_head_change":true});
        }
        Some(result)
    }
}
