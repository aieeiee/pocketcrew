use super::*;
use crate::fleet::{Model, Request, Window};
use std::{
    env, fs,
    path::PathBuf,
    sync::Barrier,
    thread,
    time::{SystemTime, UNIX_EPOCH},
};

struct Trial(PathBuf);

impl Trial {
    fn new(name: &str) -> Self {
        let dir = env::temp_dir().join(format!("crew-fleet-{}-{name}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        Self(dir.join("slots.db"))
    }

    fn register(&self, provider: &str, id: &str) -> Key {
        let slot = Slots::open(&self.0)
            .unwrap()
            .register(provider, None, id)
            .unwrap();
        Key {
            provider: slot.provider,
            number: slot.number,
        }
    }

    fn fleet(&self) -> Fleet {
        Fleet::open(&self.0).unwrap()
    }
}

impl Drop for Trial {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
        let _ = fs::remove_dir(self.0.parent().unwrap());
    }
}

fn endpoint(profile: &str) -> Endpoint {
    Endpoint {
        driver: "codex".into(),
        profile: Some(profile.into()),
        host: None,
    }
}

fn request() -> Request {
    Request {
        key: None,
        exclude: vec![],
        exclude_identity: None,
        include: Vec::new(),
        model: None,
        reserve: 0.10,
        allow_unknown: false,
        ttl: 300,
    }
}

fn window(pool: &str, amount: f64) -> Window {
    Window {
        pool: pool.into(),
        name: "weekly".into(),
        remaining: Some(amount),
        reset: None,
    }
}

fn sample(amount: f64) -> Observation {
    Observation {
        telemetry_at: None,
        signed_in: true,
        identity: Some("a".repeat(64)),
        executable: true,
        models: vec![Model {
            id: "model-a".into(),
            pool: Some("one".into()),
        }],
        windows: vec![window("one", amount)],
        note: String::new(),
    }
}

#[test]
fn binds_only_registered_slots_and_preserves_each_provider_number() {
    let trial = Trial::new("numbers");
    let mut fleet = trial.fleet();
    let a = trial.register("Provider A", "a");
    let b = trial.register("도구", "b");
    let c = trial.register("provider   a", "c");
    let first = endpoint("first");
    let mut remote = first.clone();
    remote.host = Some("remote".into());
    assert_eq!((a.number, b.number, c.number), (1, 1, 2));
    assert!(fleet.list(100).unwrap().is_empty());
    assert!(
        fleet
            .bind(
                &Key {
                    number: 3,
                    ..a.clone()
                },
                &first
            )
            .is_err()
    );
    fleet.bind(&a, &first).unwrap();
    assert!(fleet.bind(&b, &first).is_err());
    assert!(fleet.bind(&b, &endpoint("FIRST")).is_err());
    fleet.bind(&b, &remote).unwrap();
    let default = Endpoint {
        profile: None,
        ..first.clone()
    };
    fleet.bind(&c, &default).unwrap();
    assert!(fleet.bind(&b, &default).is_err());
    let items = trial.fleet().list(100).unwrap();
    assert_eq!(
        items.iter().map(|e| &e.key).collect::<Vec<_>>(),
        [&a, &b, &c]
    );
    assert_eq!(items[1].endpoint, remote);
    fleet.unbind(&a).unwrap();
    assert_eq!(fleet.list(100).unwrap().len(), 2);
    assert_eq!(Slots::read(&trial.0).unwrap().len(), 3);
}

#[test]
fn rejects_unsafe_endpoints_and_credentials() {
    for driver in ["codex", "agy", "claude", "grok"] {
        let mut ep = endpoint("p_2.alpha-1");
        ep.driver = driver.into();
        ep.host = Some("host-01".into());
        validate_endpoint(&ep).unwrap();
    }
    for bad in [
        "",
        "-o",
        "a/b",
        r"a\b",
        "..",
        "a..b",
        "a.",
        "a b",
        "a;b",
        "a@b",
        "sk-fake-key",
        "비공개",
    ] {
        assert!(validate_endpoint(&endpoint(bad)).is_err());
        let remote = Endpoint {
            host: Some(bad.into()),
            ..endpoint("one")
        };
        assert!(validate_endpoint(&remote).is_err());
    }
    for bad in ["NUL", "com1", "aUX.bin", "lpt9"] {
        assert!(validate_endpoint(&endpoint(bad)).is_err());
    }
    let unknown = Endpoint {
        driver: "shell".into(),
        ..endpoint("one")
    };
    assert!(validate_endpoint(&unknown).is_err());
}

#[test]
fn binding_changes_discard_old_samples_and_reject_late_writes() {
    let trial = Trial::new("stale");
    let key = trial.register("Example", "1");
    let mut fleet = trial.fleet();
    let mut probe = trial.fleet();
    let a = endpoint("a");
    let b = endpoint("b");
    fleet.bind(&key, &a).unwrap();
    probe.observe(&key, &a, &sample(0.6), 120).unwrap();
    for invalid in [f64::NAN, f64::INFINITY, -0.1, 1.1] {
        assert!(probe.observe(&key, &a, &sample(invalid), 121).is_err());
        assert!(
            fleet
                .reserve(
                    &Request {
                        reserve: invalid,
                        ..request()
                    },
                    121
                )
                .is_err()
        );
    }
    for ttl in [0, u64::MAX] {
        assert!(fleet.reserve(&Request { ttl, ..request() }, 121).is_err());
    }
    fleet.bind(&key, &a).unwrap();
    assert!(probe.observe(&key, &a, &sample(1.0), 119).is_err());
    assert_eq!(fleet.list(121).unwrap()[0].observation, Some(sample(0.6)));
    fleet.bind(&key, &b).unwrap();
    assert!(probe.observe(&key, &a, &sample(1.0), 123).is_err());
    let item = fleet.list(124).unwrap().remove(0);
    assert_eq!((item.observed_at, item.observation), (None, None));
    fleet.unbind(&key).unwrap();
    assert!(probe.observe(&key, &b, &sample(1.0), 125).is_err());
}

#[test]
fn login_and_logout_block_work_and_invalidate_prior_observations() {
    let trial = Trial::new("login");
    let key = trial.register("One", "1");
    let ep = endpoint("a");
    let mut fleet = trial.fleet();
    fleet.bind(&key, &ep).unwrap();
    fleet.observe(&key, &ep, &sample(0.5), 100).unwrap();
    assert!(fleet.lock_profile(&key, &endpoint("b"), 100, 110).is_err());
    let token = fleet.lock_profile(&key, &ep, 100, 110).unwrap();
    let item = trial.fleet().list(111).unwrap().remove(0);
    assert_eq!(item.observation, None);
    assert_eq!(item.busy_until, Some(210));
    assert!(fleet.lock_profile(&key, &ep, 100, 111).is_err());
    assert!(fleet.observe(&key, &ep, &sample(0.4), 111).is_err());
    assert!(fleet.reserve(&request(), 111).unwrap().is_none());
    fleet.release(&token).unwrap();
    assert!(fleet.observe(&key, &ep, &sample(0.4), 109).is_err());
    assert!(fleet.reserve(&request(), 112).unwrap().is_none());
    fleet.observe(&key, &ep, &sample(0.5), 113).unwrap();
    assert!(fleet.reserve(&request(), 113).unwrap().is_some());
}

#[test]
fn concurrent_workers_get_one_lease_and_stale_release_cannot_clear_its_successor() {
    let trial = Trial::new("race");
    let key = trial.register("One", "1");
    let mut fleet = trial.fleet();
    let ep = endpoint("one");
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs();
    fleet.bind(&key, &ep).unwrap();
    fleet.observe(&key, &ep, &sample(0.8), now).unwrap();
    let connections: Vec<_> = (0..6).map(|_| trial.fleet()).collect();
    let start = Barrier::new(connections.len());
    let winners = thread::scope(|scope| {
        let workers: Vec<_> = connections
            .into_iter()
            .map(|mut worker| {
                let start = &start;
                scope.spawn(move || {
                    start.wait();
                    worker.reserve(&request(), now).unwrap()
                })
            })
            .collect();
        workers
            .into_iter()
            .filter_map(|w| w.join().unwrap())
            .collect::<Vec<_>>()
    });
    assert_eq!(winners.len(), 1);
    let first = &winners[0];
    assert_eq!(first.key, key);
    assert!(!first.token.is_empty());
    let public = serde_json::to_string(&Fleet::read(&trial.0, now).unwrap()).unwrap();
    assert!(!public.contains(&first.token));
    assert!(fleet.unbind(&key).is_err());
    assert!(fleet.bind(&key, &endpoint("second")).is_err());
    assert!(fleet.lock_profile(&key, &ep, 300, now).is_err());
    assert!(fleet.reserve(&request(), now + 299).unwrap().is_none());
    let second = fleet.reserve(&request(), now + 300).unwrap().unwrap();
    assert_ne!(first.token, second.token);
    assert!(fleet.release(&first.token).is_err());
    assert!(fleet.consume(&first.token, now + 301).is_err());
    assert!(fleet.reserve(&request(), now + 301).unwrap().is_none());
    fleet.release(&second.token).unwrap();
    assert_eq!(fleet.list(now + 301).unwrap()[0].busy_until, None);
    fleet.unbind(&key).unwrap();
}

#[test]
fn refuses_unknown_exhausted_expired_and_out_of_pool_windows_even_with_override() {
    let trial = Trial::new("windows");
    let mut fleet = trial.fleet();
    let key = trial.register("One", "1");
    let ep = endpoint("main");
    fleet.bind(&key, &ep).unwrap();
    let req = Request {
        allow_unknown: true,
        ..request()
    };
    let mut invalid = Vec::new();
    for amount in [Some(0.0), Some(0.1), None] {
        let mut report = sample(0.9);
        report.windows.push(Window {
            remaining: amount,
            name: "short".into(),
            ..window("*", 0.0)
        });
        invalid.push(report);
    }
    let mut past = sample(0.7);
    past.windows[0].reset = Some(100);
    invalid.push(past);
    let mut other = sample(0.7);
    other.windows[0].pool = "two".into();
    invalid.push(other);
    let mut ambiguous = sample(0.7);
    ambiguous.models[0].pool = None;
    ambiguous.windows.push(window("two", 0.8));
    invalid.push(ambiguous);
    for (index, observation) in invalid.iter().enumerate() {
        let at = 100 + index as u64;
        fleet.observe(&key, &ep, observation, at).unwrap();
        assert!(
            fleet.reserve(&req, at).unwrap().is_none(),
            "{observation:?}"
        );
    }
    let mut valid = sample(0.9);
    valid.windows.push(window("two", 0.0));
    fleet.observe(&key, &ep, &valid, 200).unwrap();
    assert!(fleet.reserve(&req, 199).unwrap().is_none());
    assert!(fleet.reserve(&req, 801).unwrap().is_none());
    assert!(fleet.reserve(&req, 800).unwrap().is_some());
}

#[test]
fn override_requires_fresh_login_and_only_fills_missing_telemetry() {
    let trial = Trial::new("unknown");
    let key = trial.register("One", "1");
    let ep = endpoint("main");
    let mut fleet = trial.fleet();
    fleet.bind(&key, &ep).unwrap();
    let mut req = Request {
        allow_unknown: true,
        model: Some("model-b".into()),
        ..request()
    };
    let mut report = sample(0.0);
    report.models.clear();
    fleet.observe(&key, &ep, &report, 100).unwrap();
    assert!(fleet.reserve(&req, 100).unwrap().is_none());
    report.windows.clear();
    report.signed_in = false;
    fleet.observe(&key, &ep, &report, 101).unwrap();
    assert!(fleet.reserve(&req, 101).unwrap().is_none());
    report.signed_in = true;
    fleet.observe(&key, &ep, &report, 102).unwrap();
    assert!(
        fleet
            .reserve(
                &Request {
                    allow_unknown: false,
                    ..req.clone()
                },
                102
            )
            .unwrap()
            .is_none()
    );
    assert!(
        fleet
            .reserve(
                &Request {
                    model: None,
                    ..req.clone()
                },
                102
            )
            .unwrap()
            .is_none()
    );
    let lease = fleet.reserve(&req, 102).unwrap().unwrap();
    assert_eq!(lease.model, "model-b");
    fleet.release(&lease.token).unwrap();
    report.models = sample(0.5).models;
    fleet.observe(&key, &ep, &report, 103).unwrap();
    assert!(fleet.reserve(&req, 103).unwrap().is_none());
    req.model = None;
    assert_eq!(fleet.reserve(&req, 103).unwrap().unwrap().model, "model-a");
}

#[test]
fn selects_highest_minimum_window_then_earliest_reset_and_honors_review_filters() {
    let trial = Trial::new("ranking");
    let mut fleet = trial.fleet();
    let a = trial.register("Vendor A", "1");
    let b = trial.register("Vendor B", "2");
    let c = trial.register("Vendor A", "3");
    for (key, profile, headroom, reset) in [
        (&a, "a", 0.4, 105),
        (&b, "b", 0.6, 300),
        (&c, "c", 0.6, 200),
    ] {
        let ep = endpoint(profile);
        let mut report = sample(0.95);
        report.windows.push(Window {
            reset: Some(reset),
            ..window("*", headroom)
        });
        fleet.bind(key, &ep).unwrap();
        fleet.observe(key, &ep, &report, 100).unwrap();
    }
    let lease = fleet.reserve(&request(), 100).unwrap().unwrap();
    assert_eq!(lease.key, c);
    fleet.release(&lease.token).unwrap();
    let mut req = Request {
        exclude: vec![Key {
            provider: "vendor   a".into(),
            number: 2,
        }],
        ..request()
    };
    let lease = fleet.reserve(&req, 100).unwrap().unwrap();
    assert_eq!(lease.key, b);
    fleet.release(&lease.token).unwrap();
    req.key = Some(c);
    assert!(fleet.reserve(&req, 100).unwrap().is_none());
    req.key = Some(a.clone());
    req.model = Some("model-b".into());
    assert!(fleet.reserve(&req, 100).unwrap().is_none());
    req.model = Some("model-a".into());
    assert_eq!(fleet.reserve(&req, 100).unwrap().unwrap().key, a);
}

#[test]
fn visible_models_need_an_executable_cli_and_use_their_own_pool() {
    let trial = Trial::new("executable");
    let mut fleet = trial.fleet();
    let key = trial.register("Example", "1");
    let ep = endpoint("main");
    fleet.bind(&key, &ep).unwrap();
    let mut report = sample(0.0);
    report.models.push(Model {
        id: "model-b".into(),
        pool: Some("two".into()),
    });
    report.windows.push(window("two", 0.5));
    report.executable = false;
    fleet.observe(&key, &ep, &report, 100).unwrap();
    assert!(!available(&fleet.list(100).unwrap()[0], 100));
    let req = Request {
        allow_unknown: true,
        ..request()
    };
    assert!(fleet.reserve(&req, 100).unwrap().is_none());
    report.executable = true;
    fleet.observe(&key, &ep, &report, 101).unwrap();
    assert!(available(&fleet.list(101).unwrap()[0], 101));
    let lease = fleet.reserve(&request(), 101).unwrap().unwrap();
    assert!(!available(&fleet.list(101).unwrap()[0], 101));
    assert_eq!(lease.model, "model-b");
    fleet.release(&lease.token).unwrap();
    report.windows.push(window("*", 0.0));
    fleet.observe(&key, &ep, &report, 102).unwrap();
    assert!(!available(&fleet.list(102).unwrap()[0], 102));
    assert!(fleet.reserve(&req, 102).unwrap().is_none());
}

#[test]
fn read_never_creates_or_changes_a_registry() {
    let trial = Trial::new("readonly");
    assert!(Fleet::read(&trial.0, 100).is_err());
    assert!(!trial.0.exists());
    let key = trial.register("One", "1");
    let before = fs::read(&trial.0).unwrap();
    assert!(Fleet::read(&trial.0, 100).unwrap().is_empty());
    assert_eq!(fs::read(&trial.0).unwrap(), before);
    let mut fleet = trial.fleet();
    let ep = endpoint("a");
    fleet.bind(&key, &ep).unwrap();
    fleet.observe(&key, &ep, &sample(0.7), 100).unwrap();
    let before = fs::read(&trial.0).unwrap();
    assert_eq!(
        Fleet::read(&trial.0, 100).unwrap(),
        fleet.list(100).unwrap()
    );
    assert_eq!(fs::read(&trial.0).unwrap(), before);

    let foreign = Trial::new("foreign");
    Connection::open(&foreign.0)
        .unwrap()
        .execute_batch("CREATE TABLE other (a TEXT)")
        .unwrap();
    let before = fs::read(&foreign.0).unwrap();
    assert!(Fleet::read(&foreign.0, 100).is_err());
    assert!(Fleet::open(&foreign.0).is_err());
    assert_eq!(fs::read(&foreign.0).unwrap(), before);
}

#[test]
fn consumption_invalidates_the_used_login_until_another_probe_arrives() {
    let trial = Trial::new("consume");
    let mut fleet = trial.fleet();
    let first = trial.register("One", "1");
    let second = trial.register("One", "2");
    let other = trial.register("Other", "3");
    for (key, profile, id) in [
        (&first, "one", "a"),
        (&second, "two", "a"),
        (&other, "three", "b"),
    ] {
        let ep = endpoint(profile);
        fleet.bind(key, &ep).unwrap();
        let report = Observation {
            telemetry_at: None,
            identity: Some(id.repeat(64)),
            ..sample(0.8)
        };
        fleet.observe(key, &ep, &report, 100).unwrap();
    }
    let lease = fleet.reserve(&request(), 101).unwrap().unwrap();
    assert_eq!(lease.key, first);
    fleet.consume(&lease.token, 110).unwrap();
    assert!(fleet.consume(&lease.token, 111).is_err());
    let entries = Fleet::read(&trial.0, 111).unwrap();
    for item in &entries[..2] {
        assert_eq!(item.observed_at, None);
        assert_eq!(item.observation, None);
        assert_eq!(item.busy_until, None);
        assert!(
            fleet
                .observe(&item.key, &item.endpoint, &sample(0.9), 109)
                .is_err()
        );
    }
    assert_eq!(fleet.reserve(&request(), 111).unwrap().unwrap().key, other);
    assert!(fleet.reserve(&request(), 111).unwrap().is_none());
    fleet
        .observe(&first, &endpoint("one"), &sample(0.4), 112)
        .unwrap();
    assert_eq!(fleet.reserve(&request(), 112).unwrap().unwrap().key, first);
}

#[test]
fn one_login_on_different_machines_has_one_lease_and_cannot_review_itself() {
    let trial = Trial::new("identity");
    let local = trial.register("One", "1");
    let remote = trial.register("Two", "2");
    let local_ep = endpoint("a");
    let remote_ep = Endpoint {
        host: Some("remote".into()),
        ..local_ep.clone()
    };
    let mut fleet = trial.fleet();
    fleet.bind(&local, &local_ep).unwrap();
    fleet.bind(&remote, &remote_ep).unwrap();
    let mut report = sample(0.9);
    report.identity = Some("not-a-digest".into());
    assert!(fleet.observe(&local, &local_ep, &report, 100).is_err());
    report.identity = None;
    fleet.observe(&local, &local_ep, &report, 100).unwrap();
    assert!(fleet.reserve(&request(), 100).unwrap().is_none());
    assert!(!available(&fleet.list(100).unwrap()[0], 100));
    fleet.observe(&local, &local_ep, &sample(0.9), 101).unwrap();
    fleet
        .observe(&remote, &remote_ep, &sample(0.7), 101)
        .unwrap();
    let lease = fleet.reserve(&request(), 102).unwrap().unwrap();
    assert_eq!(lease.identity, "a".repeat(64));
    assert_eq!(lease.key, local);
    let mut other = trial.fleet();
    report.identity = Some("b".repeat(64));
    assert!(other.observe(&local, &local_ep, &report, 103).is_err());
    assert!(other.reserve(&request(), 103).unwrap().is_none());
    fleet.release(&lease.token).unwrap();
    let review = Request {
        exclude_identity: Some(lease.identity),
        ..request()
    };
    assert!(other.reserve(&review, 104).unwrap().is_none());
    other.observe(&remote, &remote_ep, &report, 105).unwrap();
    assert_eq!(other.reserve(&review, 106).unwrap().unwrap().key, remote);
}
