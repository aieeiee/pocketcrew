use super::{Cli, Model, Observation, Window, empty, public_id};
use serde_json::{Value, json};
use std::io::{BufRead, Write};

const PROTOCOL: &str = "Invalid Codex app-server response";

fn request(
    stdin: &mut impl Write,
    stdout: &mut impl BufRead,
    id: u64,
    method: &str,
    params: Value,
) -> Result<Value, String> {
    writeln!(
        stdin,
        "{}",
        json!({"method":method, "id":id, "params":params})
    )
    .map_err(|_| PROTOCOL)?;
    stdin.flush().map_err(|_| PROTOCOL)?;
    let mut line = String::new();
    loop {
        line.clear();
        if stdout.read_line(&mut line).map_err(|_| PROTOCOL)? == 0 {
            return Err(PROTOCOL.into());
        }
        let mut message: Value = serde_json::from_str(&line).map_err(|_| PROTOCOL)?;
        if message.get("id").is_none() && message["method"].is_string() {
            continue;
        }
        if message["id"] != id
            || message.get("method").is_some()
            || !message["result"].is_object()
            || message.get("error").is_some()
        {
            return Err(PROTOCOL.into());
        }
        return Ok(message["result"].take());
    }
}

fn read(stdin: impl Write, stdout: impl BufRead) -> Result<Observation, String> {
    read_account(stdin, stdout, false)
}

fn read_account(
    stdin: impl Write,
    stdout: impl BufRead,
    allow_partial: bool,
) -> Result<Observation, String> {
    inspect(stdin, stdout, allow_partial, false)
}

fn inspect(
    mut stdin: impl Write,
    mut stdout: impl BufRead,
    allow_partial: bool,
    login_only: bool,
) -> Result<Observation, String> {
    request(
        &mut stdin,
        &mut stdout,
        1,
        "initialize",
        json!({"clientInfo":{"name":"pocketcrew","title":"PocketCrew","version":env!("CARGO_PKG_VERSION")}}),
    )?;
    writeln!(stdin, r#"{{"method":"initialized"}}"#).map_err(|_| PROTOCOL)?;
    let account = request(
        &mut stdin,
        &mut stdout,
        2,
        "account/read",
        json!({"refreshToken":false}),
    )?;
    if account.get("account").is_none() {
        return Err(PROTOCOL.into());
    }
    if account["account"]["type"] != "chatgpt" {
        let note = if account["account"].is_null() {
            "Sign in to Codex with ChatGPT"
        } else {
            "Only ChatGPT login is supported"
        };
        return Ok(empty(note));
    }
    if login_only {
        return Ok(snapshot(Vec::new(), &account["account"], &Value::Null));
    }
    let limits = match request(
        &mut stdin,
        &mut stdout,
        3,
        "account/rateLimits/read",
        Value::Null,
    ) {
        Ok(limits) => limits,
        Err(_) if allow_partial => {
            let mut login = snapshot(Vec::new(), &account["account"], &Value::Null);
            login.note = "Codex quota unavailable".into();
            return Ok(login);
        }
        Err(error) => return Err(error),
    };
    let models = match read_models(&mut stdin, &mut stdout) {
        Ok(models) => models,
        Err(_) if allow_partial => Vec::new(),
        Err(error) => return Err(error),
    };
    let sample = snapshot(models, &account["account"], &limits);
    if allow_partial {
        let verified = request(
            &mut stdin,
            &mut stdout,
            20,
            "account/read",
            json!({"refreshToken":false}),
        )?;
        let current = &verified["account"];
        if current["type"] != "chatgpt"
            || sample.identity.is_none()
            || current["email"]
                .as_str()
                .and_then(|e| super::identity("codex", e))
                != sample.identity
        {
            return Err("Codex login changed during observation".into());
        }
    }
    Ok(sample)
}

fn read_models(mut stdin: impl Write, mut stdout: impl BufRead) -> Result<Vec<Model>, String> {
    let mut models = Vec::new();
    let mut cursor = Value::Null;
    for id in 4..=19 {
        let mut page = request(
            &mut stdin,
            &mut stdout,
            id,
            "model/list",
            json!({"includeHidden":false,"cursor":cursor,"limit":100,"modelProvider":"openai"}),
        )?;
        for row in page["data"].as_array().ok_or(PROTOCOL)? {
            if row["hidden"] == true {
                continue;
            }
            let slug = row["model"]
                .as_str()
                .or_else(|| row["id"].as_str())
                .filter(|id| public_id(id))
                .ok_or(PROTOCOL)?;
            if !models.iter().any(|m: &Model| m.id == slug) {
                models.push(Model {
                    id: slug.to_owned(),
                    pool: None,
                });
            }
        }
        if page["nextCursor"].is_null() {
            return Ok(models);
        }
        if !page["nextCursor"].is_string() || cursor == page["nextCursor"] {
            return Err(PROTOCOL.into());
        }
        cursor = page["nextCursor"].take();
    }
    Err("Codex model list incomplete".into())
}

fn snapshot(models: Vec<Model>, account: &Value, limits: &Value) -> Observation {
    let identity = account["email"]
        .as_str()
        .and_then(|email| super::identity("codex", email));
    let main = limits["rateLimitsByLimitId"]
        .get("codex")
        .unwrap_or(&limits["rateLimits"]);
    let mut windows = Vec::new();
    if main["limitId"].is_null() || main["limitId"] == "codex" {
        for key in ["primary", "secondary"] {
            let entry = &main[key];
            if entry.is_null() {
                continue;
            }
            let name = match entry["windowDurationMins"].as_u64() {
                Some(300) => "5h".into(),
                Some(10080) => "weekly".into(),
                Some(mins) if mins > 0 => format!("{mins}m"),
                _ => key.to_owned(),
            };
            let remaining = entry["usedPercent"]
                .as_f64()
                .filter(|n| (0.0..=100.0).contains(n))
                .map(|n| (100.0 - n) / 100.0);
            let reset = entry["resetsAt"].as_u64().filter(|&t| t > 0);
            windows.push(Window {
                pool: "*".into(),
                name,
                remaining,
                reset,
            });
        }
    }
    let included = matches!(
        account["planType"].as_str(),
        Some(
            "free"
                | "go"
                | "plus"
                | "pro"
                | "prolite"
                | "promax"
                | "team"
                | "business"
                | "edu"
                | "edu_plus"
                | "edu_pro"
        )
    ) && limits["ordinaryUsageAllowed"] == true
        && main["spendControlReached"] == false
        && main["rateLimitReachedType"].is_null()
        && main["credits"]["hasCredits"] == false
        && main["credits"]["unlimited"] == false;
    let note = if identity.is_none() {
        "Codex login identity unavailable"
    } else if !included {
        "Included usage only cannot be confirmed"
    } else if windows.is_empty()
        || windows
            .iter()
            .any(|w| w.remaining.is_none() || w.reset.is_none())
    {
        "Codex limit unavailable"
    } else if models.is_empty() {
        "Codex model list empty"
    } else {
        ""
    };
    Observation {
        telemetry_at: None,
        identity,
        signed_in: true,
        executable: note.is_empty(),
        models,
        windows,
        note: note.into(),
    }
}

pub(super) fn login(cli: &Cli<'_>) -> Result<Observation, String> {
    let (status, sample) = cli.exchange(
        &["app-server", "--stdio", "-c", r#"model_provider="openai""#],
        |stdin, stdout| inspect(stdin, stdout, true, true),
    )?;
    if !status.success() {
        return Err("Codex app-server failed".into());
    }
    Ok(sample)
}

pub(super) fn probe(cli: &Cli<'_>) -> Result<Observation, String> {
    check(cli, false)
}

pub(super) fn discover(cli: &Cli<'_>) -> Result<Observation, String> {
    check(cli, true)
}

fn check(cli: &Cli<'_>, allow_partial: bool) -> Result<Observation, String> {
    let (status, usage) = cli.exchange(
        &["app-server", "--stdio", "-c", r#"model_provider="openai""#],
        move |stdin, stdout| {
            if allow_partial {
                read_account(stdin, stdout, true)
            } else {
                read(stdin, stdout)
            }
        },
    )?;
    if !status.success() {
        return Err("Codex app-server failed".into());
    }
    Ok(usage)
}

pub(super) fn ask(cli: &Cli<'_>, model: &str, prompt: &str) -> Result<String, String> {
    let events = cli.run(
        &[
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--ephemeral",
            "--ignore-user-config",
            "--no-subagents",
            "--sandbox",
            "read-only",
            "-c",
            r#"model_provider="openai""#,
            "-c",
            r#"forced_login_method="chatgpt""#,
            "-c",
            r#"approval_policy="never""#,
            "-c",
            r#"web_search="disabled""#,
            "-c",
            r#"developer_instructions="Respond only in text. Do not use tools or files.""#,
            "--disable",
            "shell_tool",
            "--disable",
            "unified_exec",
            "--disable",
            "apps",
            "--disable",
            "plugins",
            "--disable",
            "hooks",
            "--disable",
            "browser_use",
            "--disable",
            "computer_use",
            "--disable",
            "image_generation",
            "--disable",
            "view_image",
            "--disable",
            "multi_agent",
            "--disable",
            "multi_agent_v2",
            "--disable",
            "code_mode_host",
            "--disable",
            "shell_snapshot",
            "--model",
            model,
            "-",
        ],
        prompt.to_owned(),
    )?;
    final_message(&events)
}

fn final_message(events: &str) -> Result<String, String> {
    let mut answer = None;
    let mut completed = false;
    let mut started = false;
    for line in events.lines() {
        let event: Value = serde_json::from_str(line).map_err(|_| "Invalid Codex event")?;
        if completed {
            return Err("Unexpected second Codex response".into());
        }
        match event["type"].as_str() {
            Some("thread.started") if !started => {}
            Some("turn.started") if !started => started = true,
            // Codex 0.179 reports disabled features as a warning before the first turn.
            Some("item.completed")
                if !started
                    && event["item"]["type"] == "error"
                    && event["item"]["severity"] == "warning" => {}
            Some("turn.completed") if started => completed = true,
            Some("item.started" | "item.updated" | "item.completed") if started => {
                match event["item"]["type"].as_str() {
                    Some("reasoning") => {}
                    Some("agent_message") => {
                        if event["type"] == "item.completed"
                            && event["item"]["phase"] != "commentary"
                        {
                            answer = event["item"]["text"].as_str().map(str::to_owned);
                        }
                    }
                    _ => return Err("Unexpected Codex tool or item".into()),
                }
            }
            _ => return Err("Codex did not complete the turn".into()),
        }
    }
    answer
        .filter(|_| completed)
        .ok_or_else(|| "No final Codex response".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::provider::allowed;

    fn limits() -> Value {
        json!({"ordinaryUsageAllowed":true, "accountId":"excluded",
               "rateLimits":{"limitId":"codex","spendControlReached":false,
                 "credits":{"hasCredits":false,"unlimited":false},
                 "primary":{"usedPercent":29,"windowDurationMins":10080,"resetsAt":2000}}})
    }

    fn transcript(limits: Value) -> String {
        [
            json!({"id":1,"result":{"userAgent":"ignored"}}),
            json!({"method":"account/updated","params":{"email":"excluded"}}),
            json!({"id":2,"result":{"account":{"type":"chatgpt","email":"excluded@example.org","planType":"pro"}}}),
            json!({"id":3,"result":limits}),
            json!({"id":4,"result":{"data":[{"id":"display","model":"gpt-example","hidden":false},{"model":"hidden","hidden":true}],"nextCursor":"excluded"}}),
            json!({"id":5,"result":{"data":[{"model":"gpt-other","hidden":false}],"nextCursor":null}}),
        ].into_iter().map(|v|format!("{v}\n")).collect()
    }

    #[test]
    fn fingerprint_skips_usage_and_model_list() {
        let mut sent = Vec::new();
        let login = inspect(&mut sent, transcript(limits()).as_bytes(), true, true).unwrap();
        assert!(
            login.signed_in
                && login.identity.is_some()
                && !login.executable
                && login.windows.is_empty()
        );
        let requests = String::from_utf8(sent).unwrap();
        assert_eq!(requests.lines().count(), 3);
        assert!(!requests.contains("model/list") && !requests.contains("rateLimits"));
    }

    #[test]
    fn discovery_requires_matching_second_login() {
        for (email, matches) in [
            ("excluded@example.org", true),
            ("other@example.org", false),
            ("invalid", false),
        ] {
            let mut input = transcript(limits());
            input.push_str(
                &json!({"id":20,"result":{"account":{"type":"chatgpt","email":email}}}).to_string(),
            );
            assert_eq!(
                read_account(Vec::new(), input.as_bytes(), true).is_ok(),
                matches
            );
        }
        assert!(read_account(Vec::new(), transcript(limits()).as_bytes(), true).is_err());
    }

    #[test]
    fn discovery_preserves_confirmed_evidence_when_later_calls_fail() {
        for lines in [3, 4] {
            let input = transcript(limits())
                .lines()
                .take(lines)
                .collect::<Vec<_>>()
                .join("\n");
            let mut discovery = input.clone();
            if lines == 4 {
                discovery.push_str("\n{\"id\":4,\"error\":{}}\n{\"id\":20,\"result\":{\"account\":{\"type\":\"chatgpt\",\"email\":\"excluded@example.org\"}}}\n");
            }
            let sample = read_account(Vec::new(), discovery.as_bytes(), true).unwrap();
            assert!(sample.signed_in && sample.identity.is_some() && !sample.executable);
            assert_eq!(sample.windows.len(), lines - 3);
            assert!(read(Vec::new(), input.as_bytes()).is_err());
        }
    }

    #[test]
    fn fractional_usage_preserves_remaining_and_rejects_invalid_percentages() {
        for (used, expected) in [(87.5, Some(0.125)), (-0.1, None), (100.1, None)] {
            let mut data = limits();
            data["rateLimits"]["primary"]["usedPercent"] = json!(used);
            let observation = read(Vec::new(), transcript(data).as_bytes()).unwrap();
            assert_eq!(observation.windows[0].remaining, expected);
        }
    }

    #[test]
    fn official_rpc_only_retains_visible_models_and_usage() {
        let mut sent = vec![];
        let response = read(&mut sent, transcript(limits()).as_bytes()).unwrap();
        let requests: Vec<Value> = String::from_utf8(sent)
            .unwrap()
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        assert_eq!(requests.len(), 6);
        assert_eq!(requests[0]["method"], "initialize");
        assert_eq!(requests[1]["method"], "initialized");
        assert_eq!(requests[2]["method"], "account/read");
        assert_eq!(requests[2]["params"]["refreshToken"], false);
        assert_eq!(requests[3]["method"], "account/rateLimits/read");
        assert_eq!(requests[4]["method"], "model/list");
        assert_eq!(requests[5]["params"]["cursor"], "excluded");
        assert!(response.signed_in && response.executable);
        assert_eq!(
            response.identity,
            crate::provider::identity("codex", "excluded@example.org")
        );
        let missing = transcript(limits()).replace("excluded@example.org", "unknown");
        let unverified = read(Vec::new(), missing.as_bytes()).unwrap();
        assert!(unverified.signed_in && !unverified.executable && unverified.identity.is_none());
        assert_eq!(
            response.models.iter().map(|m| &*m.id).collect::<Vec<_>>(),
            ["gpt-example", "gpt-other"]
        );
        assert_eq!(
            response.windows,
            [Window {
                pool: "*".into(),
                name: "weekly".into(),
                remaining: Some(0.71),
                reset: Some(2000)
            }]
        );
        assert!(
            !serde_json::to_string(&response)
                .unwrap()
                .contains("excluded")
        );
        assert!(allowed(&response, "gpt-example", 1999));
        assert!(!crate::provider::above_reserve(
            &response,
            "gpt-example",
            1999,
            71
        ));
        assert!(crate::provider::above_reserve(
            &response,
            "gpt-example",
            1999,
            70
        ));
        assert!(!allowed(&response, "gpt-example", 2000));
        assert!(!allowed(&response, "hidden", 10));
    }

    #[test]
    fn unavailable_credits_and_missing_quota_never_grant_execution() {
        for pointer in [
            "/ordinaryUsageAllowed",
            "/rateLimits/spendControlReached",
            "/rateLimits/credits/hasCredits",
            "/rateLimits/credits/unlimited",
            "/rateLimits/primary/usedPercent",
            "/rateLimits/primary/resetsAt",
        ] {
            let mut data = limits();
            *data.pointer_mut(pointer).unwrap() = Value::Null;
            let sample = read(Vec::new(), transcript(data).as_bytes()).unwrap();
            assert!(!allowed(&sample, "gpt-example", 1), "{pointer}");
        }
        let mut data = limits();
        data["rateLimits"]["credits"]["hasCredits"] = json!(true);
        assert!(
            !read(Vec::new(), transcript(data).as_bytes())
                .unwrap()
                .executable
        );
        let mut data = limits();
        data["ordinaryUsageAllowed"] = json!(false);
        assert!(
            !read(Vec::new(), transcript(data).as_bytes())
                .unwrap()
                .executable
        );
        let mut data = limits();
        data["rateLimits"]["secondary"] =
            json!({"usedPercent":100,"windowDurationMins":300,"resetsAt":2100});
        let both = read(Vec::new(), transcript(data).as_bytes()).unwrap();
        assert_eq!(both.windows[1].name, "5h");
        assert!(!allowed(&both, "gpt-example", 100));
    }

    #[test]
    fn api_login_and_rpc_errors_never_trigger_inference() {
        let input=b"{\"id\":1,\"result\":{}}\n{\"id\":2,\"result\":{\"account\":{\"type\":\"apiKey\"}}}\n";
        let mut sent = vec![];
        let sample = read(&mut sent, &input[..]).unwrap();
        assert!(!sample.signed_in && !sample.executable && sample.models.is_empty());
        assert!(!String::from_utf8(sent).unwrap().contains("model/list"));
        for bad in [
            r#"{"id":1,"error":{"message":"excluded"}}"#,
            r#"{"id":99,"result":{}}"#,
            "not-json",
            "",
        ] {
            assert_eq!(read(Vec::new(), bad.as_bytes()).unwrap_err(), PROTOCOL);
        }
    }

    #[test]
    fn codex_requires_a_completed_text_turn() {
        let success = concat!(
            "{\"type\":\"thread.started\",\"thread_id\":\"excluded\"}\n",
            "{\"type\":\"turn.started\"}\n",
            "{\"type\":\"item.completed\",\"item\":{\"type\":\"reasoning\",\"text\":\"excluded\"}}\n",
            "{\"type\":\"item.completed\",\"item\":{\"type\":\"agent_message\",\"text\":\"reply\"}}\n",
            "{\"type\":\"turn.completed\"}\n"
        );
        assert_eq!(final_message(success).unwrap(), "reply");
        let warning = r#"{"type":"item.completed","item":{"type":"error","severity":"warning","message":"features disabled"}}"#;
        let actual = success.replacen('\n', &format!("\n{warning}\n"), 1);
        assert_eq!(final_message(&actual).unwrap(), "reply");
        assert!(final_message(&actual.replace("warning", "error")).is_err());
        assert!(final_message(&success.replace("turn.started", "turn.missing")).is_err());
        for broken in [
            success.replace("turn.completed", "turn.failed"),
            success.replace("reasoning", "command_execution"),
            success.replace("agent_message", "file_change"),
            success.lines().take(4).collect::<Vec<_>>().join("\n"),
        ] {
            assert!(final_message(&broken).is_err());
        }
    }
}
