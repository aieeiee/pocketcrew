use pocketcrew_core::desk::Desk;
use serde_json::{Value, json};

fn run(d: &mut Desk, actor: &str, now: u64, tool: &str, a: Value) -> Result<Value, String> {
    let role = match actor {
        "lead" | "new" => "lead",
        "owner" => "owner",
        _ => "worker",
    };
    d.apply(&format!("nonce-{actor}"), actor, role, now, 10, tool, &a)
}
fn board() -> Desk {
    let mut d = Desk::default();
    assert_eq!(
        run(
            &mut d,
            "lead",
            10,
            "lead_acquire",
            json!({"expected_epoch":0})
        )
        .unwrap()["epoch"],
        1
    );
    run(
        &mut d,
        "lead",
        11,
        "task_add",
        json!({"epoch":1,"title":"repair","scope":"kb","acceptance":"tests"}),
    )
    .unwrap();
    d
}
#[test]
fn frozen_leader_loses_authority_but_saved_work_survives() {
    let mut d = board();
    run(
        &mut d,
        "lead",
        12,
        "checkpoint",
        json!({"epoch":1,"summary":"pending","next":"test"}),
    )
    .unwrap();
    let mut d: Desk = serde_json::from_value(serde_json::to_value(d).unwrap()).unwrap();
    assert!(
        run(
            &mut d,
            "new",
            19,
            "lead_acquire",
            json!({"expected_epoch":1})
        )
        .is_err()
    );
    assert!(run(&mut d, "lead", 20, "lead_renew", json!({"epoch":1})).is_err());
    assert_eq!(
        run(
            &mut d,
            "new",
            20,
            "lead_acquire",
            json!({"expected_epoch":1})
        )
        .unwrap()["epoch"],
        2
    );
    assert!(run(&mut d, "lead", 21, "lead_release", json!({"epoch":2})).is_err());
    assert!(
        d.apply(
            "different",
            "new",
            "lead",
            21,
            10,
            "lead_renew",
            &json!({"epoch":2})
        )
        .is_err()
    );
    let s = run(&mut d, "new", 21, "status", json!({})).unwrap();
    assert_eq!(s["checkpoint"]["next"], "test");
    assert_eq!(s["counts"]["queued"], 1);
    assert!(!s.to_string().contains("nonce-"));
}
#[test]
fn revoke_and_release_fence_old_requests() {
    let mut d = board();
    let revoke = json!({"expected_epoch":1,"reason":"lost session"});
    for a in ["lead", "a"] {
        assert!(run(&mut d, a, 12, "owner_revoke", revoke.clone()).is_err());
    }
    run(&mut d, "owner", 12, "owner_revoke", revoke.clone()).unwrap();
    assert!(run(&mut d, "lead", 12, "lead_renew", json!({"epoch":1})).is_err());
    assert!(
        run(
            &mut d,
            "lead",
            12,
            "lead_acquire",
            json!({"expected_epoch":2})
        )
        .is_err()
    );
    assert!(
        run(
            &mut d,
            "new",
            12,
            "lead_acquire",
            json!({"expected_epoch":1})
        )
        .is_err()
    );
    run(
        &mut d,
        "new",
        13,
        "lead_acquire",
        json!({"expected_epoch":2}),
    )
    .unwrap();
    assert!(run(&mut d, "owner", 14, "owner_revoke", revoke).is_err());
    run(&mut d, "new", 15, "lead_release", json!({"epoch":3})).unwrap();
    assert!(
        run(
            &mut d,
            "lead",
            15,
            "lead_acquire",
            json!({"expected_epoch":3})
        )
        .is_err()
    );
    assert!(run(&mut d, "a", 15, "lead_acquire", json!({"expected_epoch":2})).is_err());
    assert!(
        run(
            &mut d,
            "lead",
            15,
            "lead_acquire",
            json!({"expected_epoch":1})
        )
        .is_err()
    );
}
#[test]
fn no_lead_needed_for_normal_review() {
    let mut d = board();
    let claim = run(&mut d, "a", 25, "task_claim", json!({})).unwrap();
    assert_eq!(claim["lease"], 1);
    assert!(
        run(&mut d, "b", 26, "task_claim", json!({}))
            .unwrap()
            .is_null()
    );
    let submit = json!({"id":1,"lease":1,"outcome":"ready","evidence":"test ok"});
    assert!(run(&mut d, "b", 26, "task_report", submit.clone()).is_err());
    run(&mut d, "a", 26, "task_report", submit).unwrap();
    assert!(
        run(&mut d, "a", 27, "task_claim", json!({}))
            .unwrap()
            .is_null()
    );
    let review = run(&mut d, "b", 27, "task_claim", json!({})).unwrap();
    assert_eq!(review["status"], "reviewing");
    assert_eq!(review["evidence"], "test ok");
    assert_eq!(review["lease"], 2);
    run(&mut d, "b", 36, "task_renew", json!({"id":1,"lease":2})).unwrap();
    let result = run(
        &mut d,
        "b",
        38,
        "task_review",
        json!({"id":1,"lease":2,"accept":true,"evidence":"verified"}),
    )
    .unwrap();
    assert_eq!(result["status"], "done");
    assert_eq!(result["reviewer"], "b");
    assert!(!result.to_string().contains("nonce-"));
}
#[test]
fn timeout_requires_explicit_reconciliation() {
    let mut d = board();
    run(&mut d, "a", 12, "task_claim", json!({})).unwrap();
    run(&mut d, "lead", 19, "lead_renew", json!({"epoch":1})).unwrap();
    assert!(
        run(&mut d, "b", 22, "task_claim", json!({}))
            .unwrap()
            .is_null()
    );
    assert_eq!(
        run(&mut d, "lead", 22, "status", json!({})).unwrap()["exceptions"][0]["status"],
        "expired"
    );
    assert!(
        run(
            &mut d,
            "lead",
            22,
            "task_add",
            json!({"epoch":1,"title":"other","scope":" kb ","acceptance":"ok"})
        )
        .is_err()
    );
    run(
        &mut d,
        "lead",
        22,
        "task_decide",
        json!({"epoch":1,"id":1,"lease":1,"decision":"retry","reason":"confirmed stopped"}),
    )
    .unwrap();
    assert_eq!(
        run(&mut d, "a", 23, "task_claim", json!({})).unwrap()["lease"],
        2
    );
    assert!(
        run(
            &mut d,
            "a",
            24,
            "task_report",
            json!({"id":1,"lease":1,"outcome":"ready","evidence":"old"})
        )
        .is_err()
    );
}
#[test]
fn bounded_exceptions_and_pagination() {
    let mut d = board();
    for id in 2..=22 {
        run(
            &mut d,
            "lead",
            11,
            "task_add",
            json!({"epoch":1,"title":"test","scope":id.to_string(),"acceptance":"ok"}),
        )
        .unwrap();
    }
    for id in 1..=6 {
        run(&mut d, "a", 12, "task_claim", json!({})).unwrap();
        run(
            &mut d,
            "a",
            12,
            "task_report",
            json!({"id":id,"lease":1,"outcome":"blocked","evidence":"needs owner"}),
        )
        .unwrap();
    }
    let status = run(&mut d, "lead", 13, "status", json!({})).unwrap();
    assert_eq!(status["counts"]["blocked"], 6);
    assert_eq!(status["exceptions"].as_array().unwrap().len(), 5);
    assert_eq!(
        run(&mut d, "lead", 13, "tasks", json!({})).unwrap()["next_offset"],
        20
    );
    assert_eq!(
        run(&mut d, "lead", 13, "tasks", json!({"offset":20})).unwrap()["items"]
            .as_array()
            .unwrap()
            .len(),
        2
    );
}

#[test]
fn stale_decision_cannot_close_another_attempt() {
    let mut d = board();
    for lease in [1, 2] {
        run(&mut d, "a", 12, "task_claim", json!({})).unwrap();
        run(
            &mut d,
            "a",
            13,
            "task_report",
            json!({"id":1,"lease":lease,"outcome":"blocked","evidence":"no writes"}),
        )
        .unwrap();
        if lease == 1 {
            run(
                &mut d,
                "lead",
                13,
                "task_decide",
                json!({"id":1,"lease":1,"epoch":1,"decision":"retry","reason":"confirmed stopped"}),
            )
            .unwrap();
        }
    }
    assert!(
        run(
            &mut d,
            "lead",
            14,
            "task_decide",
            json!({"id":1,"lease":1,"epoch":1,"decision":"done","reason":"late approval"})
        )
        .is_err()
    );
    assert_eq!(
        run(&mut d, "lead", 14, "task_get", json!({"id":1})).unwrap()["status"],
        "blocked"
    );
}
