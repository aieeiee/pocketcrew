use pocketcrew_core::{
    journal::Journal,
    resources::{Binding, refresh},
};
use serde_json::{Value, json};
use std::{env, fs, path::PathBuf};

struct Trial(PathBuf);
impl Trial {
    fn new(tag: &str) -> Self {
        let d = env::temp_dir().join(format!("crew-agy-{}-{tag}", std::process::id()));
        fs::create_dir(&d).unwrap();
        Self(d.join("test.db"))
    }
    fn view(&self) -> Value {
        Journal::open(&self.0, "owner", "owner", 300)
            .unwrap()
            .call("agy_resources", &json!({}))
            .unwrap()["accounts"][0]
            .clone()
    }
}
impl Drop for Trial {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
        let _ = fs::remove_dir(self.0.parent().unwrap());
    }
}
const MODEL: &str = "claude-opus-5-5-low";
fn fixture(id: &str, remaining: f64) -> Result<(String, String), String> {
    let data = json!({"status":"SUCCESS","command":{"name":"usage","data":{"groups":[
 {"name":"Claude and GPT models","buckets":[
 {"id":"3p-weekly","window":"weekly","remaining_fraction":remaining},
 {"id":"3p-5h","window":"5h","remaining_fraction":1,"reset_time":null}]}
 ]}},"irrelevant":"NEVER_PERSIST"});
    Ok((format!("{id}\tPartner Model\n"), data.to_string()))
}
#[test]
fn late_refresh_and_error_do_not_resurrect_a_removed_model() {
    let f = Trial::new("late");
    let db = &f.0;
    refresh(db, "mini", || fixture(MODEL, 0.9)).unwrap();
    let new = "claude-sonnet-next";
    let late = refresh(db, "mini", || {
        refresh(db, "mini", || fixture(new, 0.4))?;
        fixture(MODEL, 1.)
    });
    assert!(late.unwrap_err().contains("superseded"));
    let snap = f.view();
    assert_eq!(snap["last_change"]["removed"], json!([MODEL]));
    assert_eq!(snap["last_change"]["added"], json!([new]));
    assert_eq!(snap["models"][0]["state"], "available");
    assert!(refresh(db, "mini", || Err("offline".into())).is_err());
    assert_eq!(f.view()["models"][0]["state"], "unknown");
    refresh(db, "mini", || fixture(new, 0.1)).unwrap();
    assert_eq!(f.view()["last_change"], snap["last_change"]);
    let conn = rusqlite::Connection::open(db).unwrap();
    conn.execute("UPDATE agy_catalog SET observed=observed-601", [])
        .unwrap();
    assert_eq!(f.view()["health"], "stale");
    assert_eq!(f.view()["models"][0]["state"], "unknown");
    let raw: String = conn
        .query_row("SELECT snapshot FROM agy_catalog", [], |r| r.get(0))
        .unwrap();
    assert!(!raw.contains("NEVER_PERSIST"));
}
#[test]
fn claim_is_gated_but_existing_lease_survives_rebalance() {
    let f = Trial::new("lease");
    let db = &f.0;
    let mut lead = Journal::open(db, "l", "lead", 300).unwrap();
    let mut worker = Journal::open(db, "w", "worker", 300).unwrap();
    worker
        .bind_agy(Binding::new("mini".into(), MODEL.into()).unwrap())
        .unwrap();
    lead.call(
        "lead_acquire",
        &json!({"expected_epoch":0,"request_id":"lead"}),
    )
    .unwrap();
    lead.call(
        "task_add",
        &json!({"epoch":1,"scope":"x","title":"x","acceptance":"y","request_id":"job"}),
    )
    .unwrap();
    let claim = json!({"request_id":"claim"});
    assert!(worker.call("task_claim", &claim).is_err());
    refresh(db, "mini", || fixture(MODEL, 0.)).unwrap();
    assert!(worker.call("task_claim", &claim).is_err());
    refresh(db, "mini", || fixture("claude-new", 1.)).unwrap();
    assert!(worker.call("task_claim", &claim).is_err());
    refresh(db, "mini", || fixture(MODEL, 0.9)).unwrap();
    let job = worker.call("task_claim", &claim).unwrap();
    assert_eq!(job["resource"]["model"], MODEL);
    refresh(db, "mini", || fixture("claude-new", 0.)).unwrap();
    worker.call("task_report",&json!({"id":job["id"],"lease":job["lease"],"request_id":"report","evidence":"tested","outcome":"ready"})).unwrap();
    assert_eq!(worker.call("task_claim", &claim).unwrap()["replayed"], true);
}
