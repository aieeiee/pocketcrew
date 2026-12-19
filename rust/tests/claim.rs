use pocketcrew_core::{ClaimError::*, JobStatus::*, claim};

#[test]
fn assignee_starts_a_ready_job() {
    assert_eq!(claim("a", "a", Pending, &[], false), Ok(Running));
}

#[test]
fn owner_can_claim_for_assignee() {
    assert_eq!(
        claim("owner", "a", Pending, &[(3, Some(Done))], false),
        Ok(Running)
    );
}

#[test]
fn authorization_precedes_status_even_when_forced() {
    for status in [Pending, Running] {
        assert_eq!(
            claim("b", "a", status, &[(3, None)], true),
            Err(NotAssignee)
        );
    }
}

#[test]
fn status_precedes_dependencies_even_for_owner() {
    for status in [PendingApproval, Claimed, Running, Done, Failed, Cancelled] {
        for force in [false, true] {
            assert_eq!(
                claim("owner", "a", status, &[(3, None)], force),
                Err(NotPending(status))
            );
        }
    }
}

#[test]
fn missing_and_unfinished_jobs_block_in_input_order() {
    let dependencies = [
        (9, None),
        (4, Some(Done)),
        (2, Some(Failed)),
        (3, Some(Running)),
    ];
    assert_eq!(
        claim("a", "a", Pending, &dependencies, false),
        Err(Blocked(vec![9, 2, 3]))
    );
}

#[test]
fn forced_claim_skips_dependencies() {
    assert_eq!(claim("a", "a", Pending, &[(3, None)], true), Ok(Running));
}
