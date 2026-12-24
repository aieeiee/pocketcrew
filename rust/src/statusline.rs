//! Opt-in Claude Code status line. Run
//! `crew-run claude-status --provider NAME --number N --slots ABS`
//! inside the matching local profile. Claude supplies neither a verified
//! account nor the original measurement time, so this is display-only.
use crate::fleet::{Entry, Fleet, Key, Model, Observation, Window, same_slot, valid_model};
use serde::Deserialize;
use std::{env, io::Read, path::Path};

const LIMIT: u64 = 256 * 1024;
const AUTH_TTL: u64 = 600;
const INVALID: &str = "Invalid Claude status line";
const REFRESH: &str = "Refresh the matching local Claude login first";

// Deserialize only the fields we use. In particular, never capture session,
// transcript, workspace, cost, gateway spend limits or arbitrary display text.
#[derive(Deserialize)]
struct Report {
    model: Option<ReportedModel>,
    rate_limits: Option<Limits>,
}

#[derive(Deserialize)]
struct ReportedModel {
    id: Option<String>,
}

#[derive(Deserialize, Default)]
struct Limits {
    five_hour: Option<Bucket>,
    seven_day: Option<Bucket>,
}

#[derive(Deserialize)]
struct Bucket {
    used_percentage: f64,
    resets_at: u64,
}

fn read(input: impl Read) -> Result<Report, String> {
    let mut bytes = Vec::new();
    input
        .take(LIMIT + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| INVALID)?;
    if bytes.len() as u64 > LIMIT {
        return Err("Claude status line too large".into());
    }
    serde_json::from_slice(&bytes).map_err(|_| INVALID.into())
}

fn public_model(id: &str) -> bool {
    let Some(suffix) = id.strip_prefix("claude-") else {
        return false;
    };
    let mut family = false;
    for token in suffix.split('-') {
        match token {
            "opus" | "sonnet" | "haiku" | "fable" | "mythos" if !family => family = true,
            "latest" => continue,
            value
                if matches!(value.len(), 1..=2 | 8)
                    && value.bytes().all(|b| b.is_ascii_digit()) =>
            {
                continue;
            }
            _ => return false,
        }
    }
    family && valid_model(id)
}

fn windows(limits: Limits, old: &Observation, now: u64) -> Result<Vec<Window>, String> {
    let mut result = Vec::new();
    for (name, seconds, bucket) in [
        ("5h", 5 * 3600, limits.five_hour),
        ("weekly", 7 * 86400, limits.seven_day),
    ] {
        let Some(bucket) = bucket else { continue };
        let reset = bucket.resets_at;
        if !(0.0..=100.0).contains(&bucket.used_percentage) || reset <= now || reset - now > seconds
        {
            return Err("Invalid or expired Claude quota window".into());
        }
        let remaining = (100.0 - bucket.used_percentage) / 100.0;
        if old.windows.iter().filter(|w| w.name == name).any(|w| {
            w.reset > Some(reset)
                || (w.reset == Some(reset)
                    && w.remaining.is_some_and(|r| remaining > r + f64::EPSILON))
        }) {
            return Err("Outdated Claude quota window".into());
        }
        result.push(Window {
            pool: "*".into(),
            name: name.into(),
            remaining: Some(remaining),
            reset: Some(reset),
        });
    }
    Ok(result)
}

fn local(entry: &Entry) -> bool {
    entry.endpoint.driver == "claude" && entry.endpoint.host.is_none()
}

fn profile_matches(entry: &Entry, home: &Path, config: Option<&Path>) -> bool {
    match entry.endpoint.profile.as_deref() {
        Some(slug) => {
            config.is_some_and(|dir| dir == home.join(".pocketcrew/profiles/claude").join(slug))
        }
        None => config.is_none_or(|dir| dir == home.join(".claude")),
    }
}

fn note(at: u64, now: u64) -> String {
    let age = if now.saturating_sub(at) > AUTH_TTL {
        " (stale)"
    } else {
        ""
    };
    format!("Claude status line manually attributed at Unix time {at}{age}. Display only")
}

pub fn ingest(slots: &Path, key: &Key, input: impl Read) -> Result<String, String> {
    let report = read(input)?;
    let home = env::home_dir().filter(|p| p.is_absolute()).ok_or(REFRESH)?;
    let config = env::var_os("CLAUDE_CONFIG_DIR");
    save(
        slots,
        key,
        report,
        crate::control::now(),
        &home,
        config.as_deref().map(Path::new),
    )
}

fn save(
    slots: &Path,
    key: &Key,
    report: Report,
    now: u64,
    home: &Path,
    config: Option<&Path>,
) -> Result<String, String> {
    let entry = Fleet::read(slots, now)?
        .into_iter()
        .find(|e| same_slot(&e.key, key))
        .ok_or(REFRESH)?;
    let old = entry.observation.as_ref().ok_or(REFRESH)?;
    if !local(&entry)
        || !profile_matches(&entry, home, config)
        || entry.busy_until.is_some()
        || !old.signed_in
        || old.executable
        || old.identity.is_none()
        || entry
            .observed_at
            .and_then(|at| now.checked_sub(at))
            .is_none_or(|age| age > AUTH_TTL)
        || old.telemetry_at.is_some_and(|at| at > now)
    {
        return Err(REFRESH.into());
    }
    let windows = windows(report.rate_limits.unwrap_or_default(), old, now)?;
    if windows.is_empty() {
        return Ok("Claude limits unavailable".into());
    }

    // Claude can re-render the same limits without a new model response.
    // A repaint, model change or dropped window must not refresh the clock.
    let unchanged = windows.iter().all(|w| {
        old.windows.iter().any(|prior| {
            prior.name == w.name
                && prior.reset == w.reset
                && prior
                    .remaining
                    .zip(w.remaining)
                    .is_some_and(|(a, b)| (a - b).abs() <= f64::EPSILON)
        })
    });
    let at = old.telemetry_at.filter(|_| unchanged).unwrap_or(now);
    let mut next = old.clone();
    next.telemetry_at = Some(at);
    next.note = note(at, now);
    next.models = report
        .model
        .and_then(|m| m.id)
        .filter(|id| public_model(id))
        .map(|id| Model { id, pool: None })
        .into_iter()
        .collect();
    next.windows = windows;
    if next != *old {
        Fleet::update_telemetry(slots, &entry, &next, now)?;
    }
    let values = next
        .windows
        .iter()
        .filter_map(|w| Some(format!("{} {:.1}%", w.name, w.remaining? * 100.0)))
        .collect::<Vec<_>>()
        .join(" · ");
    let label = if now.saturating_sub(at) > AUTH_TTL {
        " (stale)"
    } else {
        ""
    };
    Ok(format!("Claude {values} left{label}"))
}

/// An auth refresh is not a new quota sample. Retain the receipt timestamp
/// and only the unexpired windows for this same locally bound login.
pub fn merge(previous: &Entry, fresh: &mut Observation, now: u64) {
    if !local(previous) || !fresh.signed_in || fresh.identity.is_none() || !fresh.windows.is_empty()
    {
        return;
    }
    let Some(prior) = previous.observation.as_ref() else {
        return;
    };
    let Some(at) = prior.telemetry_at else { return };
    if !prior.signed_in || prior.identity != fresh.identity || at > now {
        return;
    }
    for w in &prior.windows {
        if w.pool == "*"
            && matches!(w.name.as_str(), "5h" | "weekly")
            && w.remaining.is_some_and(|r| (0.0..=1.0).contains(&r))
            && w.reset.is_some_and(|t| t > now)
        {
            fresh.windows.push(w.clone());
        }
    }
    if !fresh.windows.is_empty() {
        fresh.models = prior
            .models
            .iter()
            .filter(|m| public_model(&m.id) && m.pool.is_none())
            .cloned()
            .collect();
        fresh.executable = false;
        fresh.note = note(at, now);
        fresh.telemetry_at = Some(at);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{fleet::Endpoint, slots::Slots};
    use std::{fs, path::PathBuf};

    const SAMPLE: &str = r#"{
        "model":{"id":"claude-opus-5-5","display_name":"private-display"},
        "cwd":"private-directory","session_id":"private-session",
        "transcript_path":"private-transcript","email":"private-user@example.invalid",
        "rate_limits":{
            "five_hour":{"used_percentage":21.5,"resets_at":1300},
            "seven_day":{"used_percentage":100,"resets_at":2000},
            "spend_limit":{"account":"private-billing"}
        }
    }"#;

    struct Trial {
        db: PathBuf,
        key: Key,
        ep: Endpoint,
    }

    fn verified() -> Observation {
        Observation {
            signed_in: true,
            identity: Some("a".repeat(64)),
            executable: false,
            telemetry_at: None,
            windows: vec![],
            models: vec![],
            note: String::new(),
        }
    }

    impl Trial {
        fn new(test: &str) -> Self {
            let dir = env::temp_dir().join(format!("crew-claude-{}-{test}", std::process::id()));
            fs::create_dir(&dir).unwrap();
            let db = dir.join("slots.db");
            let slot = Slots::open(&db)
                .unwrap()
                .register("Assistant", None, "test")
                .unwrap();
            let key = Key {
                provider: slot.provider,
                number: slot.number,
            };
            let ep = Endpoint {
                driver: "claude".into(),
                profile: None,
                host: None,
            };
            let trial = Self { db, key, ep };
            trial.bind(&verified());
            trial
        }

        fn bind(&self, sample: &Observation) {
            let mut fleet = Fleet::open(&self.db).unwrap();
            fleet.bind(&self.key, &self.ep).unwrap();
            fleet.observe(&self.key, &self.ep, sample, 900).unwrap();
        }

        fn report(&self, raw: &str, now: u64, config: Option<&Path>) -> Result<String, String> {
            save(
                &self.db,
                &self.key,
                read(raw.as_bytes())?,
                now,
                self.db.parent().unwrap(),
                config,
            )
        }

        fn entry(&self) -> Entry {
            Fleet::read(&self.db, 1000).unwrap().pop().unwrap()
        }
    }

    impl Drop for Trial {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.db);
            let _ = fs::remove_dir(self.db.parent().unwrap());
        }
    }

    #[test]
    fn preserves_login_time_and_saves_only_quota_and_public_model() {
        let t = Trial::new("safe");
        let line = t.report(SAMPLE, 1000, None).unwrap();
        assert_eq!(line, "Claude 5h 78.5% · weekly 0.0% left");
        let e = t.entry();
        assert_eq!(e.observed_at, Some(900));
        let observed = e.observation.unwrap();
        assert_eq!(observed.telemetry_at, Some(1000));
        assert!(!observed.executable && observed.note.contains("manually attributed"));
        assert_eq!(observed.models[0].id, "claude-opus-5-5");
        assert_eq!(observed.windows[0].reset, Some(1300));
        assert_eq!(observed.windows[1].remaining, Some(0.0));
        assert!(
            !serde_json::to_string(&observed)
                .unwrap()
                .contains("private-")
        );
        let hidden = SAMPLE.replace("claude-opus-5-5", "claude-private-user");
        t.report(&hidden, 1002, None).unwrap();
        assert!(t.entry().observation.unwrap().models.is_empty());
        assert!(!String::from_utf8_lossy(&fs::read(&t.db).unwrap()).contains("private-"));
    }

    #[test]
    fn read_is_bounded_and_errors_never_echo_input() {
        let mut exact = SAMPLE.as_bytes().to_vec();
        exact.resize(LIMIT as usize, b' ');
        assert!(read(&exact[..]).is_ok());
        exact.push(b' ');
        assert!(read(&exact[..]).is_err());
        for bad in [
            r#"{"model":"private-data"}"#,
            r#"{"rate_limits":null,"rate_limits":{}}"#,
            "private-text",
        ] {
            assert_eq!(read(bad.as_bytes()).err().as_deref(), Some(INVALID));
        }
    }

    #[test]
    fn rejects_mismatched_config_and_permits_matching_named_profiles() {
        let mut t = Trial::new("profile");
        let home = t.db.parent().unwrap();
        let named = home.join(".pocketcrew/profiles/claude/personal");
        assert!(t.report(SAMPLE, 1000, Some(&named)).is_err());
        assert!(t.report(SAMPLE, 1000, Some(&home.join(".claude"))).is_ok());
        t.ep.profile = Some("personal".into());
        t.bind(&verified());
        assert!(t.report(SAMPLE, 1000, None).is_err());
        assert!(
            t.report(SAMPLE, 1000, Some(&home.join("different")))
                .is_err()
        );
        assert!(t.report(SAMPLE, 1000, Some(&named)).is_ok());
    }

    #[test]
    fn rejects_wrong_driver_remote_signed_out_and_stale_login() {
        let mut t = Trial::new("local");
        for invalid in [
            Observation {
                signed_in: false,
                ..verified()
            },
            Observation {
                identity: None,
                ..verified()
            },
            Observation {
                executable: true,
                ..verified()
            },
        ] {
            t.bind(&invalid);
            assert!(t.report(SAMPLE, 1000, None).is_err());
            assert_eq!(t.entry().observation.unwrap(), invalid);
        }
        t.bind(&verified());
        for now in [899, 1501] {
            assert_eq!(t.report(SAMPLE, now, None).err().as_deref(), Some(REFRESH));
        }
        t.ep.host = Some("other".into());
        t.bind(&verified());
        assert!(t.report(SAMPLE, 1000, None).is_err());
        t.ep.host = None;
        t.ep.driver = "codex".into();
        t.bind(&verified());
        assert!(t.report(SAMPLE, 1000, None).is_err());
    }

    #[test]
    fn missing_windows_do_not_create_quota_and_bad_data_is_atomic() {
        let t = Trial::new("invalid");
        assert_eq!(
            t.report(r#"{"rate_limits":{"spend_limit":{}}}"#, 1000, None)
                .unwrap(),
            "Claude limits unavailable"
        );
        for bad in [
            SAMPLE.replace("1300", "1000"),
            SAMPLE.replace("1300", "19001"),
            SAMPLE.replace("1300", "1300000000000"),
            SAMPLE.replace("21.5", "-0.1"),
            SAMPLE.replace("21.5", "100.01"),
            SAMPLE.replace("resets_at", "other"),
            SAMPLE.replace("used_percentage", "other"),
        ] {
            assert!(t.report(&bad, 1000, None).is_err());
        }
        assert_eq!(t.entry().observation, Some(verified()));
        let single = r#"{"rate_limits":{"seven_day":{"used_percentage":0,"resets_at":1700}}}"#;
        t.report(single, 1000, None).unwrap();
        let sample = t.entry().observation.unwrap();
        assert_eq!(sample.windows.len(), 1);
        assert_eq!(sample.windows[0].remaining, Some(1.0));
    }

    #[test]
    fn hook_does_not_initialize_databases_or_bind_new_slots() {
        let t = Trial::new("missing");
        let missing = t.db.with_extension("missing");
        assert!(ingest(&missing, &t.key, SAMPLE.as_bytes()).is_err());
        assert!(!missing.exists());
        Fleet::open(&t.db).unwrap().unbind(&t.key).unwrap();
        assert!(t.report(SAMPLE, 1000, None).is_err());
        assert!(Fleet::read(&t.db, 1000).unwrap().is_empty());
    }

    #[test]
    fn duplicate_or_replayed_quota_cannot_extend_freshness() {
        let t = Trial::new("repeat");
        t.report(SAMPLE, 1000, None).unwrap();
        t.report(SAMPLE, 1010, None).unwrap();
        assert_eq!(t.entry().observation.unwrap().telemetry_at, Some(1000));
        t.report(&SAMPLE.replace("21.5", "43.7"), 1020, None)
            .unwrap();
        assert!(t.report(SAMPLE, 1030, None).is_err());
        assert!(
            t.report(&SAMPLE.replace("1300", "1200"), 1040, None)
                .is_err()
        );
        assert_eq!(t.entry().observation.unwrap().telemetry_at, Some(1020));
    }

    #[test]
    fn fractional_percentages_survive_successive_updates() {
        let t = Trial::new("decimal");
        for (i, percent) in [
            "0.1", "1.4", "4.7", "6.6", "8.1", "9.2", "23.5", "41.2", "73.8", "92.7",
        ]
        .iter()
        .enumerate()
        {
            t.report(&SAMPLE.replace("21.5", percent), 1000 + i as u64, None)
                .unwrap();
        }
        assert_eq!(t.entry().observation.unwrap().telemetry_at, Some(1009));
    }

    #[test]
    fn refresh_retains_only_same_account_unexpired_reports_at_original_time() {
        let t = Trial::new("merge");
        t.report(SAMPLE, 1000, None).unwrap();
        let e = t.entry();
        for mut fresh in [
            Observation {
                signed_in: false,
                ..verified()
            },
            Observation {
                identity: None,
                ..verified()
            },
            Observation {
                identity: Some("b".repeat(64)),
                ..verified()
            },
        ] {
            merge(&e, &mut fresh, 1100);
            assert!(fresh.windows.is_empty() && fresh.telemetry_at.is_none());
        }
        for now in [999, 2000] {
            let mut fresh = verified();
            merge(&e, &mut fresh, now);
            assert_eq!(fresh, verified());
        }
        let mut fresh = verified();
        merge(&e, &mut fresh, 1700);
        assert_eq!(fresh.telemetry_at, Some(1000));
        assert_eq!(fresh.windows.len(), 1);
        assert_eq!(fresh.windows[0].name, "weekly");
        assert!(!fresh.executable && fresh.note.contains("stale"));
        Fleet::open(&t.db)
            .unwrap()
            .observe(&t.key, &t.ep, &fresh, 1700)
            .unwrap();
        let duplicate = r#"{"rate_limits":{"seven_day":{"used_percentage":100,"resets_at":2000}}}"#;
        assert!(t.report(duplicate, 1701, None).unwrap().contains("stale"));
        assert_eq!(t.entry().observation.unwrap().telemetry_at, Some(1000));
    }

    #[test]
    fn concurrent_login_change_blocks_old_input_even_at_same_second() {
        let t = Trial::new("race");
        let e = t.entry();
        let new = Observation {
            identity: Some("b".repeat(64)),
            ..verified()
        };
        t.bind(&new);
        let old = Observation {
            telemetry_at: Some(1000),
            ..verified()
        };
        assert!(Fleet::update_telemetry(&t.db, &e, &old, 1000).is_err());
        assert_eq!(t.entry().observation, Some(new));
    }
}
