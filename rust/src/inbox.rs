//! Per-desk decisions and immutable output versions. The journal commits each mutation.
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

const REMIND_AFTER: u64 = 6 * 60 * 60;
const MAX_BODY: usize = 16_000;
const MAX_MESSAGE: usize = 2_000;

#[derive(Default, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct Inbox {
    decisions: Vec<Decision>,
    requests: Vec<Request>,
    outputs: Vec<Output>,
}

#[derive(Clone, Copy, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum DecisionStatus {
    Open,
    Superseded,
    Approved,
    Rejected,
}

#[derive(Clone, Serialize, Deserialize)]
struct Decision {
    decision_id: u64,
    id: u64,
    question: String,
    status: DecisionStatus,
    at: u64,
    actor: String,
    supersedes_id: Option<u64>,
    successor_id: Option<u64>,
    version_id: Option<u64>,
    answer: Option<String>,
    resolved_at: Option<u64>,
}

#[derive(Clone, Copy, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Progress {
    Requested,
    Received,
    Started,
    Submitted,
    Approved,
    Rejected,
    Superseded,
}

#[derive(Clone, Serialize, Deserialize)]
struct Event {
    status: Progress,
    at: u64,
    actor: String,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(tag = "kind", rename = "output_request")]
struct Request {
    followup_job_id: u64,
    id: u64,
    status: Progress,
    at: u64,
    actor: String,
    history: Vec<Event>,
    supersedes_id: Option<u64>,
}

impl Request {
    fn update(&mut self, status: Progress, actor: &str, at: u64) {
        self.status = status;
        self.history.push(Event {
            status,
            at,
            actor: actor.into(),
        });
    }
}

#[derive(Clone, Serialize, Deserialize)]
struct Output {
    version_id: u64,
    id: u64,
    at: u64,
    actor: String,
    body: String,
    followup_job_id: Option<u64>,
}

fn number(args: &Value, name: &str) -> Result<u64, String> {
    args[name]
        .as_u64()
        .filter(|n| *n > 0)
        .ok_or_else(|| format!("expected positive {name}"))
}

fn optional(args: &Value, name: &str) -> Result<Option<u64>, String> {
    args.get(name).map(|_| number(args, name)).transpose()
}

fn text<'a>(args: &'a Value, name: &str, limit: usize) -> Result<&'a str, String> {
    args[name]
        .as_str()
        .filter(|s| !s.trim().is_empty() && s.chars().count() <= limit)
        .ok_or_else(|| format!("expected {name} up to {limit} characters"))
}

impl Inbox {
    pub fn snapshot(&self) -> Value {
        json!(self)
    }

    pub fn apply(
        &mut self,
        tool: &str,
        args: &Value,
        actor: &str,
        role: &str,
        now: u64,
    ) -> Result<Value, String> {
        let id = number(args, "id")?;
        if actor.trim().is_empty() {
            return Err("missing actor".into());
        }
        match (tool, role) {
            ("decision_ask", "lead" | "worker") => self.ask(id, args, actor, now),
            ("decision_resolve", "owner") => self.resolve(id, args, actor, now),
            ("output_request", "lead" | "owner") => self.request(id, args, actor, now),
            ("output_progress", "lead" | "worker") => self.progress(id, args, actor, now),
            ("output_submit", "lead" | "worker") => {
                let body = text(args, "body", MAX_BODY)?;
                if let Some(job) = optional(args, "followup_job_id")? {
                    self.current(id, job)?;
                }
                self.record(id, body, actor, now);
                Ok(json!(self.outputs.last()))
            }
            _ => Err("unknown inbox operation or forbidden role".into()),
        }
    }

    fn open(&self, id: u64, decision_id: u64) -> Result<usize, String> {
        let Some(index) = self
            .decisions
            .iter()
            .position(|d| d.id == id && d.decision_id == decision_id)
        else {
            return Err("conflict: decision not found on this task, refresh latest inbox".into());
        };
        let mut row = &self.decisions[index];
        if row.status == DecisionStatus::Open {
            return Ok(index);
        }
        while let Some(next) = row.successor_id
            && next > row.decision_id
            && let Some(newer) = self.decisions.get((next - 1) as usize)
            && newer.id == id
            && newer.decision_id == next
        {
            row = newer;
        }
        Err(format!(
            "conflict: decision has changed, latest decision_id={}",
            row.decision_id
        ))
    }

    fn version(&self, id: u64, version: u64) -> Result<&Output, String> {
        self.outputs
            .iter()
            .find(|o| o.id == id && o.version_id == version)
            .ok_or_else(|| {
                "conflict: version not found on this task, refresh latest outputs".into()
            })
    }

    fn ask(&mut self, id: u64, args: &Value, actor: &str, now: u64) -> Result<Value, String> {
        let question = text(args, "question", MAX_MESSAGE)?;
        let supersedes_id = optional(args, "supersedes_id")?;
        let version_id = optional(args, "version_id")?;
        if let Some(version) = version_id {
            self.version(id, version)?;
        }
        let decision_id = self.decisions.len() as u64 + 1;
        if let Some(prior) = supersedes_id {
            let index = self.open(id, prior)?;
            let previous = &mut self.decisions[index];
            previous.status = DecisionStatus::Superseded;
            previous.successor_id = Some(decision_id);
        }
        let decision = Decision {
            decision_id,
            id,
            question: question.into(),
            status: DecisionStatus::Open,
            at: now,
            actor: actor.into(),
            supersedes_id,
            successor_id: None,
            version_id,
            answer: None,
            resolved_at: None,
        };
        self.decisions.push(decision);
        Ok(json!(self.decisions.last()))
    }

    fn resolve(&mut self, id: u64, args: &Value, actor: &str, now: u64) -> Result<Value, String> {
        let index = self.open(id, number(args, "decision_id")?)?;
        let (decision, review) = match args["action"].as_str() {
            Some("approved") => (DecisionStatus::Approved, Progress::Approved),
            Some("rejected") => (DecisionStatus::Rejected, Progress::Rejected),
            _ => return Err("expected approved or rejected".into()),
        };
        let answer = args
            .get("answer")
            .map(|_| text(args, "answer", MAX_MESSAGE).map(str::to_owned))
            .transpose()?;
        let version_id = self.decisions[index].version_id;
        if let Some(expected) = optional(args, "version_id")?
            && Some(expected) != version_id
        {
            return Err("conflict: wrong output version, refresh latest decision".into());
        }
        let job = version_id
            .map(|v| self.version(id, v))
            .transpose()?
            .and_then(|o| o.followup_job_id);
        if let Some(job) = job
            && let Some(request) = self
                .requests
                .iter_mut()
                .find(|r| r.id == id && r.followup_job_id == job)
        {
            request.update(review, actor, now);
        }
        let row = &mut self.decisions[index];
        row.status = decision;
        row.answer = answer;
        row.resolved_at = Some(now);
        Ok(json!(row))
    }

    fn pending(&self, id: u64) -> Option<usize> {
        self.requests.iter().rposition(|r| {
            r.id == id
                && matches!(
                    r.status,
                    Progress::Requested | Progress::Received | Progress::Started
                )
        })
    }

    fn current(&self, id: u64, job: u64) -> Result<usize, String> {
        self.pending(id)
            .filter(|&i| self.requests[i].followup_job_id == job)
            .ok_or_else(|| {
                let latest = self
                    .requests
                    .iter()
                    .rev()
                    .find(|r| r.id == id)
                    .map(|r| r.followup_job_id);
                format!(
                    "conflict: request has changed, latest followup_job_id={}",
                    json!(latest)
                )
            })
    }

    fn request(&mut self, id: u64, args: &Value, actor: &str, now: u64) -> Result<Value, String> {
        let supersedes_id = optional(args, "supersedes_id")?;
        if let Some(job) = supersedes_id {
            let i = self.current(id, job)?;
            if now.saturating_sub(self.requests[i].at) < REMIND_AFTER {
                return Err(format!(
                    "conflict: retry after 6 hours, latest followup_job_id={job}"
                ));
            }
            self.requests[i].update(Progress::Superseded, actor, now);
        } else if let Some(i) = self.pending(id) {
            return Ok(json!(self.requests[i]));
        }
        let mut row = Request {
            followup_job_id: self.requests.len() as u64 + 1,
            id,
            status: Progress::Requested,
            at: now,
            actor: actor.into(),
            history: Vec::new(),
            supersedes_id,
        };
        row.update(Progress::Requested, actor, now);
        self.requests.push(row);
        Ok(json!(self.requests.last()))
    }

    fn progress(&mut self, id: u64, args: &Value, actor: &str, now: u64) -> Result<Value, String> {
        let job = number(args, "followup_job_id")?;
        let i = self.current(id, job)?;
        let row = &mut self.requests[i];
        let status = match (row.status, args["action"].as_str()) {
            (Progress::Requested, Some("received")) => Progress::Received,
            (Progress::Requested | Progress::Received, Some("started")) => Progress::Started,
            _ => {
                return Err(format!(
                    "conflict: invalid progress, latest followup_job_id={job}"
                ));
            }
        };
        row.update(status, actor, now);
        Ok(json!(row))
    }

    pub fn record(&mut self, id: u64, body: &str, actor: &str, now: u64) {
        if id == 0
            || actor.trim().is_empty()
            || body.trim().is_empty()
            || body.chars().count() > MAX_BODY
        {
            return;
        }
        let followup_job_id = self.pending(id).map(|i| {
            self.requests[i].update(Progress::Submitted, actor, now);
            self.requests[i].followup_job_id
        });
        self.outputs.push(Output {
            version_id: self.outputs.len() as u64 + 1,
            id,
            at: now,
            actor: actor.into(),
            body: body.into(),
            followup_job_id,
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ask(box_: &mut Inbox, id: u64, question: &str) -> Value {
        box_.apply(
            "decision_ask",
            &json!({"id":id,"question":question}),
            "author",
            "worker",
            10,
        )
        .unwrap()
    }

    fn owner(box_: &mut Inbox, tool: &str, args: Value, now: u64) -> Value {
        box_.apply(tool, &args, "operator", "owner", now).unwrap()
    }

    fn rejected(box_: &mut Inbox, tool: &str, args: Value, role: &str, at: u64) -> String {
        let before = box_.snapshot();
        let error = box_.apply(tool, &args, "caller", role, at).unwrap_err();
        assert_eq!(box_.snapshot(), before, "{tool} mutated the inbox on error");
        error
    }

    #[test]
    fn separate_questions_survive_replacement_and_restart() {
        let mut b = Inbox::default();
        assert_eq!(ask(&mut b, 1, "Design?")["decision_id"], 1);
        assert_eq!(ask(&mut b, 1, "Budget?")["decision_id"], 2);
        assert!(
            b.snapshot()["decisions"]
                .as_array()
                .unwrap()
                .iter()
                .all(|d| d["status"] == "open")
        );
        for (time, prior) in [(11, 1), (12, 3)] {
            b.apply(
                "decision_ask",
                &json!({"id":1,"question":"Design A or C?","supersedes_id":prior}),
                "lead",
                "lead",
                time,
            )
            .unwrap();
        }
        let mut b: Inbox = serde_json::from_value(b.snapshot()).unwrap();
        let err = rejected(
            &mut b,
            "decision_resolve",
            json!({"id":1,"decision_id":1,"action":"approved"}),
            "owner",
            13,
        );
        assert!(err.starts_with("conflict") && err.contains("latest decision_id=4"));
        let v = b.snapshot();
        assert_eq!(v["decisions"][0]["status"], "superseded");
        assert_eq!(v["decisions"][0]["successor_id"], 3);
        assert_eq!(v["decisions"][1]["status"], "open");
        assert_eq!(v["decisions"][3]["supersedes_id"], 3);
        assert_eq!(v["decisions"][3]["status"], "open");
    }

    #[test]
    fn only_owner_can_resolve_an_open_decision_once() {
        let mut b = Inbox::default();
        ask(&mut b, 1, "Ship?");
        let args = json!({"id":1,"decision_id":1,"action":"rejected","answer":"Needs work"});
        for role in ["worker", "lead", "runner"] {
            rejected(&mut b, "decision_resolve", args.clone(), role, 11);
        }
        let resolved = owner(&mut b, "decision_resolve", args, 12);
        assert_eq!(resolved["actor"], "author");
        assert_eq!(resolved["resolved_at"], 12);
        assert_eq!(resolved["answer"], "Needs work");
        assert_eq!(resolved["status"], "rejected");
        let error = rejected(
            &mut b,
            "decision_resolve",
            json!({"id":1,"decision_id":1,"action":"approved"}),
            "owner",
            13,
        );
        assert!(error.starts_with("conflict"));
        rejected(
            &mut b,
            "decision_ask",
            json!({"id":1,"question":"Replace?","supersedes_id":1}),
            "worker",
            14,
        );
    }

    #[test]
    fn duplicate_requests_and_six_hour_replacements_use_elapsed_time() {
        let mut b = Inbox::default();
        let initial = owner(&mut b, "output_request", json!({"id":1}), 21_590);
        assert_eq!(initial["kind"], "output_request");
        assert_eq!(initial["status"], "requested");
        assert_eq!(initial["followup_job_id"], 1);
        assert_eq!(initial["at"], 21_590);
        let mut b: Inbox = serde_json::from_str(&serde_json::to_string(&b).unwrap()).unwrap();
        let replace = json!({"id":1,"supersedes_id":1});
        for time in [21_600, 43_189] {
            assert!(
                rejected(&mut b, "output_request", replace.clone(), "owner", time)
                    .starts_with("conflict")
            );
        }
        assert_eq!(
            owner(&mut b, "output_request", json!({"id":1}), 43_190),
            initial
        );
        let next = owner(&mut b, "output_request", replace, 43_190);
        assert_eq!(next["followup_job_id"], 2);
        assert_eq!(next["supersedes_id"], 1);
        assert_eq!(b.snapshot()["requests"][0]["status"], "superseded");
        let err = rejected(
            &mut b,
            "output_submit",
            json!({"id":1,"followup_job_id":1,"body":"late"}),
            "worker",
            43_191,
        );
        assert!(err.starts_with("conflict") && err.contains("latest followup_job_id=2"));
        rejected(
            &mut b,
            "output_request",
            json!({"id":1,"supersedes_id":2}),
            "owner",
            43_192,
        );
        assert_eq!(b.snapshot()["requests"].as_array().unwrap().len(), 2);
    }

    #[test]
    fn version_specific_approval_preserves_the_exact_bytes_and_history() {
        let mut b = Inbox::default();
        owner(&mut b, "output_request", json!({"id":1}), 10);
        for (at, action) in [(11, "received"), (12, "started")] {
            b.apply(
                "output_progress",
                &json!({"id":1,"followup_job_id":1,"action":action}),
                "author",
                "worker",
                at,
            )
            .unwrap();
        }
        rejected(
            &mut b,
            "output_progress",
            json!({"id":1,"followup_job_id":1,"action":"received"}),
            "lead",
            13,
        );
        let body = "  첫 버전\r\n";
        let output = b
            .apply(
                "output_submit",
                &json!({"id":1,"followup_job_id":1,"body":body}),
                "author",
                "worker",
                14,
            )
            .unwrap();
        assert_eq!(output["version_id"], 1);
        b.apply(
            "decision_ask",
            &json!({"id":1,"version_id":1,"question":"Approve first draft?"}),
            "author",
            "worker",
            15,
        )
        .unwrap();
        b.record(1, "second version", "runner", 16);
        rejected(
            &mut b,
            "decision_resolve",
            json!({"id":1,"decision_id":1,"action":"approved","version_id":2}),
            "owner",
            17,
        );
        let decision = owner(
            &mut b,
            "decision_resolve",
            json!({"id":1,"decision_id":1,"action":"approved"}),
            18,
        );
        assert_eq!(decision["version_id"], 1);
        let view = b.snapshot();
        assert_eq!(view["outputs"][0]["body"], body);
        assert_eq!(view["outputs"][1]["body"], "second version");
        assert!(view["outputs"][1]["followup_job_id"].is_null());
        let history = view["requests"][0]["history"].as_array().unwrap();
        assert_eq!(
            history
                .iter()
                .map(|v| v["status"].as_str().unwrap())
                .collect::<Vec<_>>(),
            ["requested", "received", "started", "submitted", "approved"]
        );
        assert_eq!(
            history[4],
            json!({"status":"approved","actor":"operator","at":18})
        );
    }

    #[test]
    fn a_new_request_after_submission_keeps_reviews_on_the_original_version() {
        let mut b = Inbox::default();
        owner(&mut b, "output_request", json!({"id":1}), 10);
        let body = "가".repeat(MAX_BODY);
        let first = b
            .apply(
                "output_submit",
                &json!({"id":1,"body":body}),
                "writer",
                "lead",
                11,
            )
            .unwrap();
        assert_eq!(first["followup_job_id"], 1);
        assert_eq!(first["body"], body);
        b.apply(
            "decision_ask",
            &json!({"id":1,"question":"Publish?","version_id":1}),
            "writer",
            "lead",
            12,
        )
        .unwrap();
        let mut b: Inbox = serde_json::from_value(b.snapshot()).unwrap();
        let next = owner(&mut b, "output_request", json!({"id":1}), 13);
        assert_eq!(next["followup_job_id"], 2);
        owner(
            &mut b,
            "decision_resolve",
            json!({"id":1,"decision_id":1,"action":"rejected"}),
            14,
        );
        let view = b.snapshot();
        assert_eq!(view["requests"][0]["status"], "rejected");
        assert_eq!(view["requests"][0]["history"][2]["status"], "rejected");
        assert_eq!(view["requests"][1], next);
        assert_eq!(view["outputs"][0], first);
    }

    #[test]
    fn reports_fill_only_the_matching_pending_request_without_inventing_progress() {
        let mut b = Inbox::default();
        for id in [1, 2] {
            owner(&mut b, "output_request", json!({"id":id}), 10);
        }
        for n in 1..=8 {
            b.record(1, &format!("draft {n}"), "automation", 10 + n);
        }
        let view = b.snapshot();
        assert_eq!(view["outputs"].as_array().unwrap().len(), 8);
        assert_eq!(view["outputs"][0]["followup_job_id"], 1);
        assert!(view["outputs"][7]["followup_job_id"].is_null());
        assert_eq!(view["requests"][0]["history"].as_array().unwrap().len(), 2);
        assert_eq!(view["requests"][0]["status"], "submitted");
        assert_eq!(view["requests"][1]["status"], "requested");
        rejected(
            &mut b,
            "output_submit",
            json!({"id":1,"followup_job_id":1,"body":"duplicate"}),
            "worker",
            20,
        );
    }

    #[test]
    fn task_references_are_scoped_and_failed_validation_never_supersedes() {
        let mut b = Inbox::default();
        ask(&mut b, 1, "Original?");
        b.record(2, "foreign", "another", 10);
        owner(&mut b, "output_request", json!({"id":1}), 10);
        rejected(
            &mut b,
            "decision_ask",
            json!({"id":1,"question":"Bad version","version_id":1,"supersedes_id":1}),
            "lead",
            11,
        );
        rejected(
            &mut b,
            "decision_ask",
            json!({"id":2,"question":"Wrong task","supersedes_id":1}),
            "worker",
            11,
        );
        rejected(
            &mut b,
            "decision_resolve",
            json!({"id":2,"decision_id":1,"action":"approved"}),
            "owner",
            11,
        );
        rejected(
            &mut b,
            "output_request",
            json!({"id":2,"supersedes_id":1}),
            "owner",
            50_000,
        );
        rejected(
            &mut b,
            "output_progress",
            json!({"id":2,"followup_job_id":1,"action":"received"}),
            "worker",
            11,
        );
        rejected(
            &mut b,
            "output_submit",
            json!({"id":2,"followup_job_id":1,"body":"invalid"}),
            "worker",
            11,
        );
        rejected(
            &mut b,
            "output_submit",
            json!({"id":1,"body":"x".repeat(16_001)}),
            "worker",
            11,
        );
        rejected(&mut b, "output_request", json!({"id":1}), "worker", 11);
        rejected(
            &mut b,
            "decision_ask",
            json!({"id":1,"question":"new"}),
            "owner",
            11,
        );
        assert_eq!(b.snapshot()["decisions"][0]["status"], "open");
    }
}
