use pocketcrew_core::engine::Engine;
use serde_json::{Value, json};

fn setup() -> Engine {
    let mut e = Engine::default();
    let mut parent = Value::Null;
    for kind in ["goal", "epic", "story", "task"] {
        let job = e
            .apply(
                "owner",
                json!({"op":"create","title":kind,"kind":kind,"parent":parent}),
                1,
            )
            .unwrap();
        parent = job["id"].clone();
    }
    for w in ["a", "b"] {
        beat(&mut e, w, 50, 1);
    }
    e
}
fn beat(e: &mut Engine, worker: &str, remaining: u8, now: u64) {
    e.apply(worker,json!({"op":"heartbeat","machine":worker,"provider":"test","remaining":remaining,"reserve":10,"reset":500}),now).unwrap();
}
fn claim(e: &mut Engine, worker: &str, now: u64) -> Result<Value, String> {
    e.apply(worker, json!({"op":"claim"}), now)
}
fn submit(e: &mut Engine, worker: &str, lease: u64, now: u64) -> Result<Value, String> {
    e.apply(
        worker,
        json!({"op":"submit","id":4,"lease":lease,"base":"a".repeat(40),"commit":"b".repeat(40)}),
        now,
    )
}
fn review(e: &mut Engine, accept: bool) {
    claim(e, "a", 2).unwrap();
    let r = submit(e, "a", 1, 3).unwrap();
    assert!(submit(e, "a", 1, 3).is_err());
    assert!(claim(e, "a", 4).unwrap().is_null());
    assert_eq!(claim(e, "b", 4).unwrap()["id"], r["id"]);
    e.apply(
        "b",
        json!({"op":"review","id":r["id"],"lease":1,"accept":accept,"reason":"checked"}),
        5,
    )
    .unwrap();
}

#[test]
fn dependent_runs_only_after_successful_merge() {
    let mut e = setup();
    e.apply(
        "owner",
        json!({"op":"create","kind":"task","parent":3,"title":"next","deps":[4]}),
        1,
    )
    .unwrap();
    review(&mut e, true);
    let mut e: Engine = serde_json::from_value(json!(e)).unwrap();
    assert_eq!(e.next_merge(), Some((4, "a".repeat(40), "b".repeat(40))));
    assert!(claim(&mut e, "b", 6).unwrap().is_null());
    e.merged(4, Ok("c".repeat(40)));
    assert_eq!(claim(&mut e, "b", 7).unwrap()["id"], 5);
}
#[test]
fn rejection_and_merge_failure_are_owner_decisions() {
    for accept in [true, false] {
        let mut e = setup();
        review(&mut e, accept);
        if accept {
            e.merged(4, Err("conflict".into()));
        }
        assert_eq!(e.next_merge(), None);
        assert_eq!(json!(e)["jobs"][3]["status"], "decision");
        let d = json!({"op":"decide","id":4,"decision":"retry","reason":"fix"});
        assert!(e.apply("b", d.clone(), 6).is_err());
        e.apply("owner", d, 7).unwrap();
        assert_eq!(json!(e)["decisions"][0]["reason"], "fix");
        assert_eq!(claim(&mut e, "a", 8).unwrap()["lease"], 2);
        assert!(submit(&mut e, "a", 1, 9).is_err());
    }
}
#[test]
fn reservation_staleness_and_lease_recovery() {
    let mut e = setup();
    beat(&mut e, "a", 10, 2);
    assert!(claim(&mut e, "a", 3).is_err());
    claim(&mut e, "b", 4).unwrap();
    beat(&mut e, "a", 50, 5);
    assert!(claim(&mut e, "a", 5).unwrap().is_null());
    assert!(claim(&mut e, "a", 304).is_err());
    beat(&mut e, "a", 50, 304);
    assert_eq!(claim(&mut e, "a", 304).unwrap()["lease"], 2);
    assert!(submit(&mut e, "b", 1, 305).is_err());
    beat(&mut e, "b", 99, 501);
    assert!(claim(&mut e, "b", 501).is_err());
}
#[test]
fn invalid_parent_or_future_dependency_is_rejected() {
    let mut e = setup();
    for (parent, dep) in [(2, 4), (3, 5), (3, 1)] {
        assert!(
            e.apply(
                "owner",
                json!({"op":"create","kind":"task","title":"bad","parent":parent,"deps":[dep]}),
                2
            )
            .is_err()
        );
    }
}
