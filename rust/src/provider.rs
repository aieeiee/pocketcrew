use crate::{
    fleet::{Endpoint, Model, Observation, Window},
    resources::valid_alias,
    slots::looks_private,
};
use cli::Cli;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    io::{self, IsTerminal},
    time::{SystemTime, UNIX_EPOCH},
};

mod agy;
mod cli;
pub(crate) use cli::locate;
mod codex;
mod dedicated;
pub(crate) mod discovery;
pub use dedicated::dedicated_agy;
pub use discovery::{Found, discover, login_fingerprints};

pub fn identity(driver: &str, email: &str) -> Option<String> {
    if !matches!(driver, "codex" | "agy" | "claude") {
        return None;
    }
    let email = email.trim().to_ascii_lowercase();
    let (user, domain) = email.split_once('@')?;
    if user.is_empty()
        || domain.is_empty()
        || domain.contains('@')
        || email.len() > 320
        || email
            .chars()
            .any(|c| c.is_control() || c.is_whitespace() || "<>()[]".contains(c))
    {
        return None;
    }
    let mut hash = Sha256::new();
    hash.update(b"pocketcrew-identity-v1\0");
    hash.update(driver.as_bytes());
    hash.update(b"\0");
    hash.update(email.as_bytes());
    Some(format!("{:x}", hash.finalize()))
}

fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

fn public_id(value: &str) -> bool {
    valid_alias(value) && !value.contains("..") && !value.ends_with('.') && !looks_private(value)
}

fn empty(note: &str) -> Observation {
    Observation {
        telemetry_at: None,
        identity: None,
        signed_in: false,
        executable: false,
        models: Vec::new(),
        windows: Vec::new(),
        note: note.into(),
    }
}

fn claude(text: &str) -> Result<Observation, String> {
    let data: Value =
        serde_json::from_str(text).map_err(|_| "Invalid Claude authentication response")?;
    let logged_in = data["loggedIn"]
        .as_bool()
        .ok_or("Missing Claude authentication state")?;
    if !logged_in {
        return Ok(empty("Sign in using Claude Code"));
    }
    if data["authMethod"] != "claude.ai" {
        return Ok(empty("Only Claude subscription login is supported"));
    }
    Ok(Observation {
        telemetry_at: None,
        signed_in: true,
        identity: data["email"]
            .as_str()
            .and_then(|email| identity("claude", email)),
        ..empty("Use Claude Code directly. Subscription routing and quota are unavailable")
    })
}

fn grok(models: &str, usage: Option<&str>) -> Observation {
    let mut listed = Vec::new();
    for line in models.lines().map(str::trim) {
        let Some(id) = line.strip_prefix("* ").or_else(|| line.strip_prefix("- ")) else {
            continue;
        };
        let id = id.strip_suffix(" (default)").unwrap_or(id);
        if id.starts_with("grok-") && public_id(id) && !listed.iter().any(|m: &Model| m.id == id) {
            listed.push(Model {
                id: id.into(),
                pool: None,
            });
        }
    }
    let signed_in = usage
        .and_then(|s| serde_json::from_str::<Value>(s).ok())
        .is_some_and(|v| {
            v.as_object().is_some_and(|o| {
                !o.contains_key("error")
                    && o.get("loggedIn") != Some(&Value::Bool(false))
                    && o.get("authenticated") != Some(&Value::Bool(false))
                    && o.get("success") != Some(&Value::Bool(false))
                    && o.iter().any(|(key, value)| {
                        let key = key.to_ascii_lowercase();
                        ["usage", "plan", "limit", "remaining", "quota", "used"]
                            .iter()
                            .any(|field| key.contains(field))
                            && match value {
                                Value::Number(_) => true,
                                Value::Object(map) => !map.is_empty(),
                                Value::Array(list) => !list.is_empty(),
                                Value::String(plan) => key == "plan" && !plan.trim().is_empty(),
                                _ => false,
                            }
                    })
            })
        });
    let note = if signed_in {
        "Grok plan detected. Subscription-only execution unavailable"
    } else {
        "Grok login and plan usage unconfirmed"
    };
    Observation {
        telemetry_at: None,
        signed_in,
        models: listed,
        ..empty(note)
    }
}

fn inspect(cli: &Cli<'_>, driver: &str) -> Result<Observation, String> {
    match driver {
        "codex" => codex::probe(cli),
        "agy" => agy::probe(cli),
        "claude" => {
            let (status, output) = cli.output(&["auth", "status", "--json"], String::new())?;
            let observed = claude(&output)?;
            if !status.success() && observed.signed_in {
                return Err("Claude login check failed".into());
            }
            Ok(observed)
        }
        "grok" => {
            let usage = cli.run(&["usage", "--json"], String::new()).ok();
            let models = cli.run(&["models"], String::new()).unwrap_or_default();
            Ok(grok(&models, usage.as_deref()))
        }
        _ => Err("Unknown CLI driver".into()),
    }
}

pub fn probe(endpoint: &Endpoint) -> Result<Observation, String> {
    #[cfg(unix)]
    let _guard = dedicated::guard(&endpoint.driver)?;
    let cli = Cli::new(endpoint, false, 30)?;
    inspect(&cli, &endpoint.driver)
}

fn verify_login(sample: &Observation, expected: &str) -> Result<(), String> {
    if sample.identity.as_deref() != Some(expected) || expected.len() != 64 {
        return Err("CLI login changed or is unverified. Reconnect this slot".into());
    }
    Ok(())
}

#[cfg(test)]
fn allowed(sample: &Observation, model: &str, now: u64) -> bool {
    above_reserve(sample, model, now, 0)
}
fn above_reserve(sample: &Observation, model: &str, now: u64, reserve_percent: u8) -> bool {
    if !sample.signed_in || !sample.executable || reserve_percent >= 100 {
        return false;
    }
    let Some(row) = sample.models.iter().find(|m| m.id == model) else {
        return false;
    };
    let mut found = false;
    for w in sample
        .windows
        .iter()
        .filter(|w| w.pool == "*" || Some(&w.pool) == row.pool.as_ref())
    {
        if w.remaining
            .is_none_or(|r| r <= reserve_percent as f64 / 100.0)
            || w.reset.is_some_and(|t| t <= now)
        {
            return false;
        }
        found = true;
    }
    found
}

pub fn ask(
    endpoint: &Endpoint,
    model: &str,
    prompt: &str,
    timeout: u64,
    expected_identity: &str,
    reserve_percent: u8,
) -> Result<String, String> {
    if !crate::fleet::valid_model(model)
        || prompt.trim().is_empty()
        || prompt.len() > 1024 * 1024
        || timeout == 0
    {
        return Err("Invalid model, prompt, or timeout".into());
    }
    if !matches!(endpoint.driver.as_str(), "agy" | "codex") {
        return Err("Subscription-only execution unavailable for this CLI".into());
    }
    #[cfg(unix)]
    let _guard = dedicated::guard(&endpoint.driver)?;
    let cli = Cli::new(endpoint, false, timeout)?;
    let sample = inspect(&cli, &endpoint.driver)?;
    verify_login(&sample, expected_identity)?;
    if !above_reserve(&sample, model, now(), reserve_percent) {
        return Err("Model or included usage unavailable. Refresh this slot".into());
    }
    let answer = match endpoint.driver.as_str() {
        "agy" => agy::ask(&cli, model, prompt)?,
        "codex" => codex::ask(&cli, model, prompt)?,
        _ => unreachable!(),
    };
    if answer.trim().is_empty() {
        return Err("CLI returned an empty answer".into());
    }
    Ok(answer)
}

pub fn auth(endpoint: &Endpoint, logout: bool) -> Result<(), String> {
    if endpoint.profile.is_none() {
        return Err("Shared login is managed only by the official CLI".into());
    }
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() || !io::stderr().is_terminal() {
        return Err("Run login or logout in an interactive local terminal".into());
    }
    let args: &[&str] = match (endpoint.driver.as_str(), logout) {
        ("codex", false) => &["login", "--device-auth"],
        ("codex", true) => &["logout"],
        ("claude", false) => &["auth", "login", "--claudeai"],
        ("claude", true) => &["auth", "logout"],
        _ => return Err("Isolated login unavailable. Use a separate OS login".into()),
    };
    let cli = Cli::new(endpoint, !logout, 30)?;
    let status = cli
        .command()
        .args(args)
        .status()
        .map_err(|_| "Could not start official CLI")?;
    if !status.success() {
        return Err("Official CLI authentication command failed".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn endpoint(driver: &str, profile: Option<&str>) -> Endpoint {
        Endpoint {
            driver: driver.into(),
            profile: profile.map(str::to_owned),
            host: None,
        }
    }

    #[test]
    fn pinning_uses_driver_and_normalized_login_and_fails_on_change() {
        let expected = "8ecbdbee318dc64f18f4f8b2521f21bc9004be186b424c4930350fdb998e0a07";
        let mut sample = empty("");
        assert!(verify_login(&sample, expected).is_err());
        sample.identity = identity("codex", "  User@Example.Org ");
        assert_eq!(sample.identity.as_deref(), Some(expected));
        assert!(verify_login(&sample, expected).is_ok());
        sample.identity = identity("codex", "another@example.org");
        assert!(verify_login(&sample, expected).is_err());
        sample.identity = identity("agy", "user@example.org");
        assert!(verify_login(&sample, expected).is_err());
        for input in [
            "",
            "unknown",
            "user@",
            "@host",
            "u@host@more",
            "bad user@host",
        ] {
            assert!(identity("codex", input).is_none());
        }
    }

    #[test]
    fn shared_profiles_and_invalid_requests_do_not_launch_a_cli() {
        for driver in ["codex", "claude", "grok", "agy"] {
            let shared = endpoint(driver, None);
            assert!(auth(&shared, true).unwrap_err().contains("Shared login"));
            assert!(auth(&shared, false).unwrap_err().contains("Shared login"));
            for model in [
                "--help",
                "bad slug",
                "john@example.org",
                "a/../b",
                "sk-private",
            ] {
                assert!(
                    ask(&shared, model, "x", 1, "", 0)
                        .unwrap_err()
                        .starts_with("Invalid")
                );
            }
            for name in ["../out", r"C:\Windows", "NUL", "..", "COM1.txt"] {
                assert!(probe(&endpoint(driver, Some(name))).is_err());
            }
        }
        for driver in ["grok", "claude"] {
            assert!(
                ask(&endpoint(driver, None), "listed-model", "x", 1, "", 0)
                    .unwrap_err()
                    .contains("unavailable")
            );
        }
    }

    #[test]
    fn observations_never_include_account_details() {
        let data=claude(r#"{"loggedIn":true,"authMethod":"claude.ai","email":"secret@example.org","orgId":"private"}"#).unwrap();
        assert!(data.signed_in && !data.executable);
        assert!(data.models.is_empty() && data.windows.is_empty());
        let output = serde_json::to_string(&data).unwrap();
        assert!(!output.contains("secret") && !output.contains("private"));
        assert!(
            !claude(r#"{"loggedIn":true,"authMethod":"api_key"}"#)
                .unwrap()
                .signed_in
        );
        assert!(!claude(r#"{"loggedIn":false}"#).unwrap().signed_in);
        assert!(claude("{}").is_err());
    }

    #[test]
    fn grok_model_listing_is_not_a_quota_or_login_check() {
        let sample = grok(
            "  * grok-4.6 (default)\r\n  - grok-4.5\n  - grok-4.6\nmail@example.org\n  - grok-a@example.org",
            None,
        );
        assert_eq!(
            sample.models.iter().map(|m| &*m.id).collect::<Vec<_>>(),
            ["grok-4.6", "grok-4.5"]
        );
        assert!(!sample.signed_in && !sample.executable && sample.windows.is_empty());
        assert!(!grok("", Some(r#"{"error":"failed"}"#)).signed_in);
        assert!(!grok("", Some(r#"{"message":"unavailable"}"#)).signed_in);
        assert!(!grok("", Some(r#"{"loggedIn":false,"usage":0}"#)).signed_in);
        assert!(grok("", Some(r#"{"usage":0}"#)).signed_in);
    }
}
