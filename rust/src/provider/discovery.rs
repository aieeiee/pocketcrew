//! Local inventory. The only directory listing is one level of PocketCrew
//! profile names. Authentication and usage are read through the official CLIs.
use super::{Cli, cli, inspect};
use crate::fleet::{Endpoint, Observation, validate_endpoint};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    env, fs,
    path::Path,
    sync::Mutex,
    thread,
    time::{Duration, Instant},
};

const DRIVERS: [&str; 4] = ["codex", "agy", "claude", "grok"];
const MAX_NAMED: usize = 8;
const MAX_DIRECTORY_ENTRIES: usize = 256;
const WORKERS: usize = 4;
const PROBE_SECONDS: u64 = 8;
const DISCOVERY_SECONDS: u64 = 20;

/// Internal node response. The identity in an observation is a one-way login
/// fingerprint for matching, and must be omitted from user-facing views.
#[derive(Serialize, Deserialize, Clone, Debug)]
#[serde(deny_unknown_fields)]
pub struct Found {
    pub driver: String,
    pub profile: Option<String>,
    pub observation: Option<Observation>,
}

fn plain_directory(path: &Path) -> bool {
    let Ok(meta) = fs::symlink_metadata(path) else {
        return false;
    };
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return false;
        }
    }
    meta.is_dir() && !meta.is_symlink()
}

fn named(home: &Path, driver: &str) -> Vec<String> {
    if !matches!(driver, "claude" | "codex") {
        return Vec::new();
    }
    let mut root = home.to_path_buf();
    for part in [".pocketcrew", "profiles", driver] {
        root.push(part);
        if !plain_directory(&root) {
            return Vec::new();
        }
    }
    let Ok(entries) = fs::read_dir(root) else {
        return Vec::new();
    };
    let mut names = BTreeMap::new();
    for entry in entries.take(MAX_DIRECTORY_ENTRIES).flatten() {
        let Ok(name) = entry.file_name().into_string() else {
            continue;
        };
        let endpoint = Endpoint {
            driver: driver.into(),
            profile: Some(name.clone()),
            host: None,
        };
        if validate_endpoint(&endpoint).is_err() || !plain_directory(&entry.path()) {
            continue;
        }
        // Fleet indexes profile names without case. Never arbitrarily pick
        // one of two distinct directories that would alias in the registry.
        names
            .entry(name.to_ascii_lowercase())
            .and_modify(|slot| *slot = None)
            .or_insert(Some(name));
    }
    names.into_values().flatten().take(MAX_NAMED).collect()
}

fn inventory(home: &Path, installed: impl Fn(&str) -> bool) -> Vec<Found> {
    let mut defaults = Vec::new();
    let mut profiles = Vec::new();
    for driver in DRIVERS {
        if !installed(driver) {
            continue;
        }
        let default = Found {
            driver: driver.into(),
            profile: None,
            observation: None,
        };
        for name in named(home, driver) {
            profiles.push(Found {
                profile: Some(name),
                ..default.clone()
            });
        }
        defaults.push(default);
    }
    defaults.extend(profiles);
    defaults
}

fn collect(
    found: &mut [Found],
    deadline: Instant,
    status: impl Fn(&Endpoint, u64) -> Option<Observation> + Sync,
) {
    let workers = found.len().min(WORKERS);
    let pending = Mutex::new(found.iter_mut());
    thread::scope(|scope| {
        for _ in 0..workers {
            // Resource exhaustion or a slow CLI leaves the installed endpoint
            // visible with unknown status instead of reporting a false logout.
            let _ = thread::Builder::new().spawn_scoped(scope, || {
                while let Some(row) = pending.lock().ok().and_then(|mut items| items.next()) {
                    let seconds = deadline
                        .saturating_duration_since(Instant::now())
                        .as_secs()
                        .min(PROBE_SECONDS);
                    if seconds == 0 {
                        break;
                    }
                    let endpoint = Endpoint {
                        driver: row.driver.clone(),
                        profile: row.profile.clone(),
                        host: None,
                    };
                    row.observation = status(&endpoint, seconds);
                }
            });
        }
    });
}

pub fn discover() -> Vec<Found> {
    scan(false)
}

pub fn login_fingerprints() -> Vec<Found> {
    let Some(home) = env::home_dir().filter(|p| p.is_absolute()) else {
        return Vec::new();
    };
    let mut found = inventory(&home, |driver| {
        driver != "grok" && cli::locate(driver, &home).is_ok()
    });
    collect(
        &mut found,
        Instant::now() + Duration::from_secs(12),
        |endpoint, seconds| {
            #[cfg(unix)]
            let _guard = super::dedicated::guard(&endpoint.driver).ok()?;
            let cli = Cli::new(endpoint, false, seconds).ok()?;
            match endpoint.driver.as_str() {
                "agy" => super::agy::login(&cli).ok(),
                "codex" => super::codex::login(&cli).ok(),
                "claude" => inspect(&cli, "claude").ok(),
                _ => None,
            }
        },
    );
    found
}

pub(crate) fn scan(background: bool) -> Vec<Found> {
    let Some(home) = env::home_dir().filter(|p| p.is_absolute()) else {
        return Vec::new();
    };
    let deadline = Instant::now() + Duration::from_secs(DISCOVERY_SECONDS);
    let mut found = inventory(&home, |driver| cli::locate(driver, &home).is_ok());
    collect(&mut found, deadline, |endpoint, seconds| {
        #[cfg(unix)]
        let _guard = super::dedicated::guard(&endpoint.driver).ok()?;
        let timeout = match (background, endpoint.driver.as_str()) {
            (true, "agy") => 150,
            (true, _) => 40,
            _ => seconds,
        };
        let cli = Cli::new(endpoint, false, timeout).ok()?;
        match endpoint.driver.as_str() {
            "agy" => super::agy::discover(&cli).ok(),
            "codex" => super::codex::discover(&cli).ok(),
            "grok" => inspect(&cli, "grok").ok().filter(|o| o.signed_in),
            _ => inspect(&cli, &endpoint.driver).ok(),
        }
    });
    found
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        path::PathBuf,
        sync::atomic::{AtomicUsize, Ordering},
    };

    struct Home(PathBuf);
    impl Home {
        fn new(label: &str) -> Self {
            let root =
                env::temp_dir().join(format!("crew-discovery-{}-{label}", std::process::id()));
            fs::create_dir(&root).unwrap();
            Self(root)
        }

        fn profile(&self, driver: &str, name: &str) -> PathBuf {
            let path = self.0.join(".pocketcrew/profiles").join(driver).join(name);
            fs::create_dir_all(&path).unwrap();
            path
        }
    }
    impl Drop for Home {
        fn drop(&mut self) {
            if self.0.parent() == Some(env::temp_dir().as_path()) && plain_directory(&self.0) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
    }

    #[test]
    fn installed_only_defaults_first_and_only_isolated_drivers_get_named_profiles() {
        let home = Home::new("installed");
        for driver in DRIVERS {
            home.profile(driver, "team");
        }
        home.profile("codex", "alpha");
        let items = inventory(&home.0, |d| d != "claude");
        let pairs: Vec<_> = items
            .iter()
            .map(|f| (f.driver.as_str(), f.profile.as_deref()))
            .collect();
        assert_eq!(
            pairs,
            [
                ("codex", None),
                ("agy", None),
                ("grok", None),
                ("codex", Some("alpha")),
                ("codex", Some("team"))
            ]
        );
        assert!(inventory(&home.0, |_| false).is_empty());
    }

    #[test]
    fn skips_files_secrets_reserved_names_and_nested_directories() {
        let home = Home::new("boundaries");
        let profile = home.profile("claude", "team");
        fs::create_dir(profile.join("nested")).unwrap();
        fs::write(profile.parent().unwrap().join("regular"), b"ignored").unwrap();
        for name in [
            "case..bad",
            "no space",
            "fake@example.invalid",
            "sk-ignore",
            "api_key",
            ".hidden",
        ] {
            home.profile("claude", name);
        }
        assert_eq!(named(&home.0, "claude"), ["team"]);
        assert!(named(&home.0, "codex").is_empty());
        assert!(!home.0.join(".pocketcrew/profiles/codex").exists());
    }

    #[cfg(unix)]
    #[test]
    fn rejects_linked_ancestors_and_profile_aliases() {
        use std::os::unix::fs::symlink;
        let home = Home::new("symlink");
        let profile = home.profile("codex", "real");
        symlink(&profile, profile.parent().unwrap().join("linked")).unwrap();
        assert_eq!(named(&home.0, "codex"), ["real"]);
        let nested = home.0.join("other");
        fs::create_dir(&nested).unwrap();
        symlink(home.0.join(".pocketcrew"), nested.join(".pocketcrew")).unwrap();
        assert!(named(&nested, "codex").is_empty());
    }

    #[test]
    fn profile_count_and_probe_time_are_bounded() {
        let home = Home::new("bounds");
        for i in 0..MAX_NAMED + 3 {
            home.profile("claude", &format!("user{i:02}"));
        }
        let mut rows = inventory(&home.0, |d| d == "claude");
        assert_eq!(rows.len(), MAX_NAMED + 1);
        assert_eq!(rows[1].profile.as_deref(), Some("user00"));
        collect(&mut rows, Instant::now(), |_, _| {
            panic!("expired probe was started")
        });
        assert!(rows.iter().all(|r| r.observation.is_none()));
    }

    #[test]
    fn parallel_status_is_bounded_and_failures_stay_unknown() {
        let home = Home::new("workers");
        for i in 0..MAX_NAMED {
            home.profile("claude", &format!("user{i}"));
        }
        let mut rows = inventory(&home.0, |_| true);
        let active = AtomicUsize::new(0);
        let peak = AtomicUsize::new(0);
        let calls = AtomicUsize::new(0);
        let deadline = Instant::now() + Duration::from_secs(DISCOVERY_SECONDS);
        collect(&mut rows, deadline, |ep, seconds| {
            assert!(ep.host.is_none() && (1..=PROBE_SECONDS).contains(&seconds));
            let n = active.fetch_add(1, Ordering::SeqCst) + 1;
            peak.fetch_max(n, Ordering::SeqCst);
            calls.fetch_add(1, Ordering::SeqCst);
            let until = Instant::now() + Duration::from_secs(1);
            while peak.load(Ordering::SeqCst) < 2 && Instant::now() < until {
                thread::yield_now();
            }
            active.fetch_sub(1, Ordering::SeqCst);
            (ep.driver == "claude").then(|| super::super::empty("Signed out"))
        });
        assert_eq!(calls.load(Ordering::SeqCst), rows.len());
        assert!((2..=WORKERS).contains(&peak.load(Ordering::SeqCst)));
        for row in &rows {
            assert_eq!(row.observation.is_some(), row.driver == "claude");
        }
    }

    #[test]
    fn node_round_trip_uses_only_the_existing_public_login_hash() {
        let sample = super::super::claude(r#"{"loggedIn":true,"authMethod":"claude.ai","email":"private@example.invalid","orgId":"private-organization"}"#).unwrap();
        let found = Found {
            driver: "claude".into(),
            profile: None,
            observation: Some(sample),
        };
        let wire = serde_json::to_string(&found).unwrap();
        assert!(!wire.contains('@') && !wire.contains("private"));
        let restored: Found = serde_json::from_str(&wire).unwrap();
        let observed = restored.observation.unwrap();
        assert_eq!(
            observed.identity,
            super::super::identity("claude", "PRIVATE@example.invalid")
        );
        assert!(!observed.executable);
    }
}
