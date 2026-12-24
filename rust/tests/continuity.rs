use pocketcrew_core::desk::Desk;
use serde_json::{Value, json};

#[test]
fn admissions_serialize_overlaps_without_blocking_unrelated_work() {
    let mut d = Desk::default();
    lead(&mut d, "one", 1, "lead_sync", json!({})).unwrap();
    for (index, path) in ["src/a.rs", "src/A.rs", "src/b.rs"].into_iter().enumerate() {
        lead(&mut d,"one",2,"dispatch",json!({"epoch":1,"title":"change","scope":format!("files-{index}"),"acceptance":"verified","paths":[path]})).unwrap();
    }
    let claim = |d: &mut Desk, id, now, cap| {
        d.apply("runner","worker","runner",now,10,"run_claim",&json!({"id":id,"lease":0,"key":{"provider":"Codex","number":1},"identity":"account","max_wip":cap}))
    };
    claim(&mut d, 1, 3, 1).unwrap();
    assert_eq!(claim(&mut d, 2, 4, 2).unwrap_err(), "path conflict");
    assert_eq!(claim(&mut d, 3, 4, 1).unwrap_err(), "wip limit");
    claim(&mut d, 3, 4, 2).unwrap();
    claim(&mut d, 2, 13, 2).unwrap();
}

fn lead(d: &mut Desk, session: &str, time: u64, op: &str, args: Value) -> Result<Value, String> {
    d.apply(session, session, "lead", time, 10, op, &args)
}

#[test]
fn idle_polling_and_duplicate_checkpoints_cannot_hold_lead() {
    let mut d = Desk::default();
    assert_eq!(
        lead(&mut d, "one", 1, "lead_sync", json!({})).unwrap()["expires"],
        11
    );
    let checkpoint = json!({"epoch":1,"summary":"compiled","next":"review"});
    lead(&mut d, "one", 6, "checkpoint", checkpoint.clone()).unwrap();
    lead(&mut d, "one", 12, "checkpoint", checkpoint.clone()).unwrap();
    assert_eq!(
        lead(&mut d, "one", 15, "lead_sync", json!({})).unwrap()["expires"],
        16
    );
    assert_eq!(
        lead(&mut d, "one", 16, "lead_sync", json!({})).unwrap()["mine"],
        false
    );
    let takeover = lead(&mut d, "two", 16, "lead_sync", json!({})).unwrap();
    assert_eq!(takeover["epoch"], 2);
    assert_eq!(takeover["checkpoint"]["next"], "review");
    assert!(lead(&mut d, "one", 17, "checkpoint", checkpoint).is_err());
    assert!(lead(&mut d, "one", 27, "lead_sync", json!({})).is_err());
}
