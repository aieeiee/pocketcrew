#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum JobStatus {
    PendingApproval,
    Pending,
    Claimed,
    Running,
    Done,
    Failed,
    Cancelled,
}

#[derive(Debug, PartialEq, Eq)]
pub enum ClaimError {
    NotAssignee,
    NotPending(JobStatus),
    Blocked(Vec<i64>),
}

/// Evaluate an assigned job against a snapshot. A missing dependency has no status.
/// The caller must persist the transition atomically with its snapshot checks.
pub fn claim(
    actor: &str,
    assignee: &str,
    status: JobStatus,
    dependencies: &[(i64, Option<JobStatus>)],
    force: bool,
) -> Result<JobStatus, ClaimError> {
    if actor != assignee && actor != "owner" {
        return Err(ClaimError::NotAssignee);
    }
    if status != JobStatus::Pending {
        return Err(ClaimError::NotPending(status));
    }
    if !force {
        let blockers: Vec<_> = dependencies
            .iter()
            .filter_map(|&(id, state)| (state != Some(JobStatus::Done)).then_some(id))
            .collect();
        if !blockers.is_empty() {
            return Err(ClaimError::Blocked(blockers));
        }
    }
    Ok(JobStatus::Running)
}

pub mod bootstrap;
pub mod candidate;
pub mod capacity;
pub mod catalog;
pub mod control;
pub mod desk;
pub mod devices;
pub mod distribution;
pub mod engine;
pub mod fleet;
pub mod gate;
pub mod inbox;
pub mod journal;
pub mod merge;
pub mod monitor;
pub mod node;
pub mod order;
pub mod owned_process;
pub mod pairing;
pub mod peer_jobs;
pub mod peer_report;
pub mod pressure;
pub mod protocol;
pub mod provider;
pub mod resources;
pub mod runner;
pub mod session_inventory;
pub mod slots;
pub mod statusline;
