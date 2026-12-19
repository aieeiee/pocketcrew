use super::{Cli, Model, Observation, Window, empty, now, public_id};
use crate::catalog::{Catalog, utc_seconds};
use serde_json::{Value, json};

pub(super) fn probe(cli: &Cli<'_>) -> Result<Observation, String> {
    check(cli, false)
}
pub(super) fn discover(cli: &Cli<'_>) -> Result<Observation, String> {
    check(cli, true)
}
pub(super) fn login(cli: &Cli<'_>) -> Result<Observation, String> {
    let (status, login) = cli.output(&["login", "--status"], String::new())?;
    if status.code() == Some(1) {
        return Ok(empty("Sign in with the official agy CLI"));
    }
    if !status.success() {
        return Err("AGY login check failed".into());
    }
    Ok(Observation {
        signed_in: true,
        identity: login_identity(&login),
        ..empty("AGY quota unavailable")
    })
}
fn check(cli: &Cli<'_>, allow_partial: bool) -> Result<Observation, String> {
    let initial = login(cli)?;
    if !initial.signed_in {
        return Ok(initial);
    }
    let usage = match cli.run(&["usage", "--json"], String::new()) {
        Err(_) if allow_partial => return Ok(initial),
        result => result?,
    };
    let verified = cli.run(&["login", "--status"], String::new())?;
    if initial.identity.is_none() || login_identity(&verified) != initial.identity {
        return Err("AGY login changed during observation".into());
    }
    let result = cli
        .run(&["models"], String::new())
        .and_then(|models| parse(&models, &usage, &verified, now()));
    if allow_partial && result.is_err() {
        return Ok(Catalog::usage_only(&usage)
            .and_then(|c| from_catalog(c, &verified, now()))
            .unwrap_or(initial));
    }
    result
}

fn login_identity(login: &str) -> Option<String> {
    let mut matches = login.lines().filter_map(|line| {
        let line = line.trim().to_ascii_lowercase();
        let account = line.strip_prefix("signed in as ")?;
        let email = account.split_whitespace().next()?.trim_matches(['<', '>']);
        super::identity("agy", email)
    });
    let first = matches.next()?;
    matches.next().is_none().then_some(first)
}

fn parse(models: &str, usage: &str, login: &str, now: u64) -> Result<Observation, String> {
    from_catalog(Catalog::parse(models, usage)?, login, now)
}

fn from_catalog(catalog: Catalog, login: &str, now: u64) -> Result<Observation, String> {
    let identity = login_identity(login);
    let view = catalog.view(now);
    let mut models = Vec::new();
    let mut windows = Vec::new();
    for row in view["models"].as_array().ok_or("Missing AGY models")? {
        let id = row["id"]
            .as_str()
            .filter(|id| public_id(id))
            .ok_or("Invalid AGY model")?;
        let pool = row["pool"]
            .as_str()
            .filter(|_| row["state"] != "unknown")
            .unwrap_or("unmapped");
        models.push(Model {
            id: id.into(),
            pool: Some(pool.into()),
        });
    }
    for group in view["pools"].as_array().ok_or("Missing AGY groups")? {
        let Some(pool) = group["name"].as_str().filter(|name| {
            name.eq_ignore_ascii_case("Claude and GPT models")
                || name.eq_ignore_ascii_case("Gemini Models")
        }) else {
            continue;
        };
        for bucket in group["windows"].as_array().ok_or("Missing AGY windows")? {
            let Some(name) = bucket["window"].as_str().filter(|id| public_id(id)) else {
                continue;
            };
            let remaining = bucket["remaining_fraction"].as_f64();
            let reset = bucket["reset_time"].as_str().and_then(utc_seconds);
            windows.push(Window {
                pool: pool.into(),
                name: name.into(),
                remaining,
                reset,
            });
        }
    }
    let executable =
        identity.is_some() && models.iter().any(|m| m.pool.as_deref() != Some("unmapped"));
    Ok(Observation {
        telemetry_at: None,
        signed_in: true,
        executable,
        models,
        windows,
        note: if identity.is_none() {
            "AGY login identity unavailable".into()
        } else if executable {
            String::new()
        } else {
            "AGY quota groups unavailable".into()
        },
        identity,
    })
}

const SETTINGS: &str = concat!(
    r#"{"useG1Credits":false,"toolPermission":"strict","permissions":{"deny":["#,
    r#""read_file(*)","write_file(*)","command(*)","unsandboxed(*)","#,
    r#""read_url(*)","execute_url(*)","download_url(*)","mcp(*)"]}}"#,
);

pub(super) fn ask(cli: &Cli<'_>, model: &str, prompt: &str) -> Result<String, String> {
    let message = json!({"event":"user","message":{"content":prompt}});
    let events = cli.run(
        &[
            "--no-server",
            "--disable-slash-commands",
            "--mode",
            "plan",
            "--settings",
            SETTINGS,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            model,
        ],
        format!("{message}\n"),
    )?;
    final_message(&events)
}

fn final_message(events: &str) -> Result<String, String> {
    let mut answer = None;
    for line in events.lines() {
        if answer.is_some() {
            return Err("Unexpected second AGY response".into());
        }
        let event: Value = serde_json::from_str(line).map_err(|_| "Invalid AGY event")?;
        match event["event"].as_str() {
            Some("init") => {}
            Some("step_update")
                if matches!(
                    event["step_update"]["step_type"].as_str(),
                    Some("user_input" | "agent_response" | "checkpoint" | "thinking")
                ) => {}
            Some("result") if event["result"]["status"] == "SUCCESS" => {
                answer = Some(
                    event["result"]["response"]
                        .as_str()
                        .ok_or("Missing AGY response")?
                        .to_owned(),
                );
            }
            _ => return Err("Unexpected AGY tool, step, or failed turn".into()),
        }
    }
    answer.ok_or_else(|| "No final AGY response".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::provider::allowed;

    #[test]
    fn agy_requires_an_unambiguous_official_login_line() {
        let expected = crate::provider::identity("agy", "user@example.org");
        assert_eq!(
            login_identity("Signed in as User@EXAMPLE.ORG (Personal)\r\n"),
            expected
        );
        assert_eq!(
            login_identity("signed in as <user@example.org> (Personal)"),
            expected
        );
        assert_eq!(login_identity("Not signed in as user@example.org"), None);
        assert_eq!(
            login_identity("Signed in as a@example.org\nSigned in as b@example.org"),
            None
        );
    }

    #[test]
    fn model_groups_must_have_both_valid_windows() {
        let models =
            "gemini-4-neon-high\tGemini\nclaude-opus-5-5\tOpus\ngpt-main\tGPT\nother\tOther\n";
        let mut usage = json!({"status":"SUCCESS","command":{"name":"usage","data":{
        "email":"excluded@example.com",
        "groups":[
            {"name":"Gemini Models","buckets":[
                {"id":"short","window":"5h","remaining_fraction":1.0,"reset_time":"1970-01-01T00:00:00Z"},
                {"id":"long","window":"weekly","remaining_fraction":0.3,"reset_time":"1970-01-01T00:05:00Z"}]},
            {"name":"Claude and GPT models","buckets":[
                {"id":"short","window":"5h","remaining_fraction":0.0,"reset_time":"1970-01-01T00:10:00Z"},
                {"id":"long","window":"weekly","remaining_fraction":0.9,"reset_time":"1970-01-01T00:15:00Z"}]},
            {"name":"excluded","buckets":[]}
        ]}}});
        let login = "Signed in as excluded@example.com (personal)";
        let sample = parse(models, &usage.to_string(), login, 100).unwrap();
        assert!(sample.executable && sample.signed_in);
        assert!(!serde_json::to_string(&sample).unwrap().contains("excluded"));
        assert_eq!(sample.windows.len(), 4);
        assert_eq!(sample.windows[0].reset, None);
        assert_eq!(sample.windows[1].reset, Some(300));
        assert!(allowed(&sample, "gemini-4-neon-high", 100));
        assert!(!allowed(&sample, "gemini-4-neon-high", 300));
        assert_eq!(sample.models[1].pool, sample.models[2].pool);
        for id in ["claude-opus-5-5", "gpt-main", "other", "missing"] {
            assert!(!allowed(&sample, id, 100));
        }
        usage["command"]["data"]["groups"][0]["buckets"]
            .as_array_mut()
            .unwrap()
            .pop();
        let incomplete = parse(models, &usage.to_string(), login, 100).unwrap();
        assert_eq!(incomplete.models[0].pool.as_deref(), Some("unmapped"));
        assert!(!allowed(&incomplete, "gemini-4-neon-high", 100));
    }

    #[test]
    fn headless_protocol_disables_credit_and_rejects_steps_other_than_text() {
        let settings: Value = serde_json::from_str(SETTINGS).unwrap();
        assert_eq!(settings["useG1Credits"], false);
        assert_eq!(settings["toolPermission"], "strict");
        for deny in [
            "write_file(*)",
            "read_file(*)",
            "command(*)",
            "mcp(*)",
            "read_url(*)",
        ] {
            assert!(
                settings["permissions"]["deny"]
                    .as_array()
                    .unwrap()
                    .contains(&json!(deny))
            );
        }
        let response = concat!(
            "{\"event\":\"init\",\"conversation_id\":\"excluded\"}\n",
            "{\"event\":\"step_update\",\"step_update\":{\"step_type\":\"agent_response\"}}\n",
            "{\"event\":\"result\",\"result\":{\"status\":\"SUCCESS\",\"response\":\"answer\"}}\n"
        );
        assert_eq!(final_message(response).unwrap(), "answer");
        assert!(final_message(&response.replace("SUCCESS", "ERROR")).is_err());
        assert!(final_message(&response.replace("agent_response", "run_command")).is_err());
        assert!(final_message(&response.repeat(2)).is_err());
    }
}
