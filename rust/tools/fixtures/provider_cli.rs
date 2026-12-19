//! Offline protocol fixture for tools/runner_flow.py. No network or account storage.
use std::{
    env, fs,
    io::{self, BufRead, Read, Write},
    path::Path,
    process, thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

fn trace(root: &Path, driver: &str, kind: &str, text: &str) {
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let event = format!("{stamp}-{}.{driver}.{kind}", process::id());
    fs::write(root.join("trace").join(event), text).unwrap();
}

fn balance(root: &Path, driver: &str) -> u8 {
    let percent = fs::read_to_string(root.join(format!("{driver}.weekly")))
        .unwrap()
        .trim()
        .parse::<u8>()
        .unwrap();
    assert!(percent <= 100);
    trace(root, driver, "probe", &percent.to_string());
    percent
}

fn server(root: &Path) {
    let user = if root.join("changed-login").exists() {
        "replacement"
    } else {
        "first"
    };
    let reset = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs()
        + 3600;
    let mut input = io::stdin().lock().lines();
    for method in [
        "initialize",
        "initialized",
        "account/read",
        "account/rateLimits/read",
        "model/list",
        "account/read",
    ] {
        let Some(request) = input.next() else { return };
        let request = request.unwrap();
        assert!(request.contains(&format!(r#""method":"{method}""#)));
        let data = match method {
            "initialize" => r#"{"id":1,"result":{}}"#.into(),
            "initialized" => continue,
            "account/read" => {
                assert!(request.contains(r#""refreshToken":false"#));
                r#"{"id":2,"result":{"account":{"type":"chatgpt","email":"USER@example.invalid","planType":"plus"}}}"#
                    .replace("USER", user)
                    .replace("\"id\":2,", if request.contains("\"id\":20,") { "\"id\":20," } else { "\"id\":2," })
            }
            "account/rateLimits/read" => r#"{"id":3,"result":{"ordinaryUsageAllowed":true,"rateLimits":{"limitId":"codex","spendControlReached":false,"credits":{"hasCredits":false,"unlimited":false},"primary":{"windowDurationMins":300,"usedPercent":1,"resetsAt":RESET},"secondary":{"windowDurationMins":10080,"usedPercent":USED,"resetsAt":RESET}}}}"#
                .replace("RESET", &reset.to_string()).replace("USED", &(100-balance(root,"codex")).to_string()),
            "model/list" => r#"{"id":4,"result":{"data":[{"model":"fixture-codex","hidden":false}],"nextCursor":null}}"#.into(),
            _ => unreachable!(),
        };
        println!("{data}");
        io::stdout().flush().unwrap();
    }
}

fn turn(root: &Path, driver: &str, args: &[String]) {
    let model = if driver == "codex" {
        "fixture-codex"
    } else {
        "gemini-fixture"
    };
    assert!(args.windows(2).any(|pair| pair == ["--model", model]));
    if driver == "codex" {
        assert!(args.iter().any(|arg| arg == "--ephemeral"));
        assert!(
            args.windows(2)
                .any(|pair| pair == ["--sandbox", "read-only"])
        );
    } else {
        assert!(
            args.iter()
                .any(|arg| arg.contains(r#""useG1Credits":false"#))
        );
        assert!(args.iter().any(|arg| arg == "--no-server"));
    }
    let mut input = String::new();
    io::stdin().read_to_string(&mut input).unwrap();
    trace(root, driver, "turn", &input);
    let reviewing = input.contains("Independently assess");
    if !reviewing && input.contains("parallel-") {
        fs::write(root.join(format!("{driver}.entered")), b"").unwrap();
        let deadline = Instant::now() + Duration::from_secs(15);
        while !root.join("continue").is_file() {
            assert!(Instant::now() < deadline, "second worker never arrived");
            thread::sleep(Duration::from_millis(30));
        }
    }
    let result = if reviewing {
        if input.contains("mapping-example") && !root.join("review-valid").exists() {
            "invalid verdict"
        } else if input.contains("decline-example") {
            r#"{"accept":false,"evidence":"The requested counterexample is missing"}"#
        } else {
            r#"{"accept":true,"evidence":"Independent fixture verified the requested result"}"#
        }
    } else if input.contains("mapping-example") {
        r#"{"answer":"Use scale","edits":{"consumer.py":"from mathlib import scale\\nscale(2)"}}"#
    } else if input.contains("develop-example") {
        r#"{"answer":"Implement the missing result","edits":{"logic.rs":"pub fn result() -> u32 { 42 }"}}"#
    } else if input.contains("change-example") {
        r#"{"answer":"Revised the greeting","edits":{"note.txt":"updated"}}"#
    } else if input.contains("wrong-file") {
        r#"{"answer":"Unrequested change","edits":{"outside.txt":"unapproved"}}"#
    } else {
        r#"{"answer":"Synthetic answer from the worker"}"#
    };
    let escaped = result.replace('"', "\\\"");
    if driver == "codex" {
        println!(r#"{{"type":"turn.started"}}"#);
        println!(
            r#"{{"type":"item.completed","item":{{"type":"agent_message","text":"{escaped}"}}}}"#
        );
        println!(r#"{{"type":"turn.completed"}}"#);
    } else {
        println!(r#"{{"event":"result","result":{{"status":"SUCCESS","response":"{escaped}"}}}}"#);
    }
}

fn main() {
    let exe = env::current_exe().unwrap().canonicalize().unwrap();
    let root = exe.parent().unwrap().parent().unwrap();
    assert_eq!(
        env::home_dir().unwrap().canonicalize().unwrap(),
        root.join("home")
    );
    assert!(root.join("trace").is_dir());
    let driver = exe.file_stem().unwrap().to_str().unwrap();
    let args: Vec<_> = env::args().skip(1).collect();
    match (driver, args.first().map(String::as_str)) {
        ("codex", Some("app-server")) => server(root),
        ("agy", Some("login")) if args == ["login", "--status"] => {
            let label=fs::read_to_string(root.join("agy.user")).unwrap_or_else(|_|"second".into());
            println!("Signed in as {label}@example.invalid (personal)");
        }
        ("agy", Some("models")) => println!("gemini-fixture\tGemini fixture"),
        ("agy", Some("usage")) if args == ["usage", "--json"] => {
            let remaining = balance(root, "agy") as f64 / 100.0;
            let usage = r#"{"status":"SUCCESS","command":{"name":"usage","data":{"groups":[{"name":"Gemini Models","buckets":[{"id":"short","window":"5h","remaining_fraction":1},{"id":"long","window":"weekly","remaining_fraction":REMAINING,"reset_time":"2099-01-01T00:00:00Z"}]}]}}}"#;
            println!("{}", usage.replace("REMAINING", &remaining.to_string()));
        }
        ("codex", Some("exec")) | ("agy", Some("--no-server")) => turn(root, driver, &args),
        ("verify", None) => {
            let commit = env::var("CREW_CANDIDATE").unwrap();
            assert_eq!(fs::read_to_string(".git/HEAD").unwrap().trim(), commit);
            assert_eq!(fs::read_to_string("note.txt").unwrap(), "updated");
            trace(root, driver, "gate", &commit);
            if !root.join("gate-passes").is_file() {
                process::exit(17);
            }
        }
        _ => panic!("unexpected fixture command"),
    }
}
