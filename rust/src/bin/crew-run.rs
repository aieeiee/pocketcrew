//! Single-user controller and one-shot node. All executable policy stays outside MCP.
use pocketcrew_core::{
    control,
    fleet::{Endpoint, Fleet, Key, validate_endpoint},
    node, provider,
    slots::Slots,
};
use serde_json::{Value, json};
use std::{collections::BTreeMap, env, path::PathBuf};

const HELP: &str = "crew-run <command> [--db ABS] [--slots ABS]
  register --provider NAME [--label LABEL] [--request ID]
  bind --provider NAME --number N --driver codex|agy|claude|grok [--profile NAME] [--ssh HOST]
  unbind | login | logout --provider NAME --number N [--dedicated]
  mcp-config --actor ALIAS [--format json|toml]
  claude-status --provider NAME --number N --slots ABS
  probe [--provider NAME --number N]
  list
  once | watch [--config ABS]
  node  (one binary request over authenticated SSH)";
type Options = BTreeMap<String, String>;

fn key(opts: &mut Options) -> Result<Key, String> {
    let provider = opts.remove("--provider").ok_or(HELP)?;
    let number = opts
        .remove("--number")
        .and_then(|s| s.parse::<u64>().ok())
        .filter(|n| *n > 0)
        .ok_or(HELP)?;
    Ok(Key { provider, number })
}

fn done(opts: &Options) -> Result<(), String> {
    if opts.is_empty() {
        Ok(())
    } else {
        Err("Unexpected command option. See crew-run --help".into())
    }
}

fn run() -> Result<Value, String> {
    let mut args = env::args().skip(1);
    let op = args.next().unwrap_or_else(|| "--help".into());
    if op == "--help" {
        println!("{HELP}");
        return Ok(Value::Null);
    }
    if op == "node" && args.next().is_none() {
        node::serve()?;
        return Ok(Value::Null);
    }
    if op == "node-dedicated-agy" {
        let logout = match args.next().as_deref() {
            Some("login") => false,
            Some("logout") => true,
            _ => return Err(HELP.into()),
        };
        if args.next().is_some() {
            return Err(HELP.into());
        }
        provider::dedicated_agy(logout)?;
        return Ok(Value::Null);
    }
    if op == "node-auth" {
        let ep = Endpoint {
            driver: args.next().ok_or(HELP)?,
            profile: Some(args.next().ok_or(HELP)?),
            host: None,
        };
        validate_endpoint(&ep)?;
        let logout = match args.next().as_deref() {
            Some("login") => false,
            Some("logout") => true,
            _ => return Err(HELP.into()),
        };
        if args.next().is_some() {
            return Err(HELP.into());
        }
        provider::auth(&ep, logout)?;
        return Ok(Value::Null);
    }
    let mut opts = Options::new();
    let mut dedicated = false;
    while let Some(k) = args.next() {
        if matches!(op.as_str(), "login" | "logout") && k == "--dedicated" && !dedicated {
            dedicated = true;
            continue;
        }
        if !k.starts_with("--") || opts.insert(k, args.next().ok_or(HELP)?).is_some() {
            return Err(HELP.into());
        }
    }
    let db = opts.remove("--db").map(PathBuf::from).unwrap_or(
        env::current_exe()
            .map_err(|_| HELP)?
            .with_file_name("data")
            .join("desk.db"),
    );
    let slots = opts
        .remove("--slots")
        .map(PathBuf::from)
        .or_else(|| env::var_os("CREW_SLOTS").map(PathBuf::from))
        .unwrap_or_else(|| db.with_file_name("slots.db"));
    if !slots.is_absolute() || !db.is_absolute() || slots == db {
        return Err(HELP.into());
    }
    if op == "mcp-config" {
        let actor = opts
            .remove("--actor")
            .filter(|a| {
                !a.trim().is_empty()
                    && a.trim() == a
                    && a.chars().count() <= 96
                    && !a.chars().any(char::is_control)
            })
            .ok_or(HELP)?;
        let format = opts.remove("--format").unwrap_or_else(|| "json".into());
        done(&opts)?;
        let command = env::current_exe()
            .map_err(|_| HELP)?
            .with_file_name(format!("crew-mcp{}", env::consts::EXE_SUFFIX));
        if !command.is_file() {
            return Err("Install crew-mcp next to crew-run".into());
        }
        std::fs::create_dir_all(db.parent().ok_or(HELP)?)
            .map_err(|_| "Cannot create desk directory")?;
        let options = json!([
            "--db",
            db,
            "--slots",
            slots,
            "--actor",
            actor,
            "--role",
            "lead",
            "--auto-lead"
        ]);
        return match format.as_str() {
            "json" => Ok(json!({"mcpServers":{"pocketcrew":{"command":command,"args":options}}})),
            "toml" => {
                println!(
                    "[mcp_servers.pocketcrew]\ncommand = {}\nargs = {}",
                    json!(command),
                    options
                );
                Ok(Value::Null)
            }
            _ => Err(HELP.into()),
        };
    }
    if op == "list" {
        done(&opts)?;
        let mut report = control::summary(&slots)?;
        report["slots"] = if slots.exists() {
            json!(Slots::read(&slots)?)
        } else {
            json!([])
        };
        return Ok(report);
    }
    if op == "register" {
        let provider = opts.remove("--provider").ok_or(HELP)?;
        let label = opts.remove("--label");
        let request = opts.remove("--request").unwrap_or_else(|| {
            format!(
                "local-{}-{}",
                std::process::id(),
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap_or_default()
                    .as_nanos()
            )
        });
        done(&opts)?;
        std::fs::create_dir_all(slots.parent().ok_or(HELP)?)
            .map_err(|_| "Cannot create data directory")?;
        return Ok(json!(Slots::open(&slots)?.register(
            &provider,
            label.as_deref(),
            &request
        )?));
    }
    if !slots.is_file() && op != "watch" {
        return Err("Register a slot first".into());
    }
    if matches!(op.as_str(), "once" | "watch") {
        let config = opts.remove("--config").map(PathBuf::from);
        done(&opts)?;
        let policy = pocketcrew_core::runner::Policy::load(config.as_deref())?;
        return pocketcrew_core::runner::run(&db, &slots, policy, op == "watch");
    }
    if op == "claude-status" {
        let key = key(&mut opts)?;
        done(&opts)?;
        let line = pocketcrew_core::statusline::ingest(&slots, &key, std::io::stdin().lock())?;
        println!("{line}");
        return Ok(Value::Null);
    }
    let mut fleet = Fleet::open(&slots)?;
    if op == "probe" && opts.is_empty() {
        for item in fleet.list(control::now())? {
            if item.busy_until.is_none()
                && let Err(e) = control::refresh(&mut fleet, &item)
            {
                eprintln!("{} {} · {}", item.key.provider, item.key.number, e);
            }
        }
        return control::summary(&slots);
    }
    let key = key(&mut opts)?;
    match op.as_str() {
        "bind" => {
            let endpoint = Endpoint {
                driver: opts.remove("--driver").ok_or(HELP)?,
                profile: opts.remove("--profile"),
                host: opts.remove("--ssh"),
            };
            done(&opts)?;
            if matches!(endpoint.driver.as_str(), "agy" | "grok") && endpoint.profile.is_some() {
                return Err("Use a separate OS login for this CLI".into());
            }
            fleet.bind(&key, &endpoint)?;
        }
        "unbind" => {
            done(&opts)?;
            fleet.unbind(&key)?;
        }
        "probe" | "login" | "logout" => {
            done(&opts)?;
            let item = control::entry(&fleet, &key)?;
            if op == "probe" {
                control::refresh(&mut fleet, &item)?;
            } else {
                control::authenticate(&mut fleet, &item, op == "logout", dedicated)?;
            }
            let mut row = json!(control::entry(&fleet, &key)?);
            if let Some(o) = row["observation"].as_object_mut() {
                o.remove("identity");
            }
            return Ok(row);
        }
        _ => return Err(HELP.into()),
    }
    Ok(json!({"ok":true,"key":key}))
}

fn main() {
    match run() {
        Ok(Value::Null) => {}
        Ok(value) => println!("{value}"),
        Err(e) => {
            eprintln!("{e}");
            std::process::exit(1);
        }
    }
}
