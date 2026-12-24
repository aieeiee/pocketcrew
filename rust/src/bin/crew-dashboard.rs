//! Local operator controls. Read-only snapshots, explicit owner decisions and manual provider probes.
use pocketcrew_core::{
    bootstrap, control, devices,
    fleet::{Endpoint, Fleet, Key},
    journal, monitor,
    pairing::Pairing,
    peer_jobs, peer_report,
    slots::Slots,
};
use serde::Deserialize;
use serde_json::json;
use std::{
    env,
    error::Error,
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};
use tiny_http::{Header, Method, Request, Response, Server};

const USAGE: &str = "crew-dashboard [--db <absolute desk.db>] [--slots <absolute slots.db>] [--headless | [--port <local port>] [--open]]";
type Result<T> = std::result::Result<T, Box<dyn Error + Send + Sync>>;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Register {
    provider: String,
    label: Option<String>,
    request_id: String,
}

fn header<'a>(req: &'a Request, key: &'static str) -> Option<&'a str> {
    let mut matches = req.headers().iter().filter(|h| h.field.equiv(key));
    let value = matches.next()?.value.as_str();
    matches.next().is_none().then_some(value)
}
fn reply(req: Request, status: u16, ty: &str, body: impl Into<String>) {
    let mut res = Response::from_string(body).with_status_code(status);
    for (name, val) in [
        ("Content-Type", ty),
        ("Cache-Control", "no-store"),
        (
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        ),
        ("X-Content-Type-Options", "nosniff"),
        ("Cross-Origin-Resource-Policy", "same-origin"),
        ("Referrer-Policy", "no-referrer"),
    ] {
        res.add_header(Header::from_bytes(name, val).unwrap());
    }
    let _ = req.respond(res);
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ConnectionRequest {
    key: Key,
    endpoint: Option<Endpoint>,
}

fn operation(req: Request, registry: &Path, input: ConnectionRequest) {
    let result = (|| -> std::result::Result<(), String> {
        let mut fleet = Fleet::open(registry)?;
        match (req.url(), input.endpoint) {
            ("/api/bind", Some(ep)) => {
                if matches!(ep.driver.as_str(), "agy" | "grok") && ep.profile.is_some() {
                    return Err("Use a separate OS login".into());
                }
                devices::link(registry, input.key, ep).map(|_| ())
            }
            ("/api/unbind", None) => fleet.unbind(&input.key),
            ("/api/probe", None) => {
                let entry = control::entry(&fleet, &input.key)?;
                control::refresh(&mut fleet, &entry)
            }
            _ => Err("Invalid connection request".into()),
        }
    })();
    let (code, response) = match result {
        Ok(()) => (200, json!({"ok":true})),
        Err(e) => (409, json!({"error":e})),
    };
    reply(
        req,
        code,
        "application/json; charset=utf-8",
        response.to_string(),
    );
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[serde(tag = "tool", rename_all = "snake_case")]
enum OwnerAction {
    DecisionResolve {
        id: u64,
        decision_id: u64,
        request_id: String,
        action: String,
        answer: Option<String>,
    },
    OutputRequest {
        id: u64,
        request_id: String,
        supersedes_id: Option<u64>,
    },
}
impl OwnerAction {
    fn execute(self, db: &Path) -> std::result::Result<serde_json::Value, String> {
        if !db.is_file() {
            return Err("conflict: missing project".into());
        }
        let (tool, args) = match self {
            Self::DecisionResolve {
                id,
                decision_id,
                request_id,
                action,
                answer,
            } => {
                let mut args = json!({"id":id,"request_id":request_id,"decision_id":decision_id,"action":action});
                if let Some(text) = answer.filter(|a| !a.trim().is_empty()) {
                    args["answer"] = json!(text);
                }
                ("decision_resolve", args)
            }
            Self::OutputRequest {
                id,
                request_id,
                supersedes_id,
            } => {
                let mut args = json!({"id":id,"request_id":request_id});
                if let Some(old) = supersedes_id {
                    args["supersedes_id"] = json!(old);
                }
                ("output_request", args)
            }
        };
        let mut owner = journal::Journal::open(db, "dashboard", "owner", 60)?;
        owner.call(tool, &args)
    }
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DeviceRequest {
    host: Option<String>,
}
fn device_action(mut req: Request, path: &Path) {
    const JSON: &str = "application/json; charset=utf-8";
    if req.url() == "/api/connect" {
        let Ok(input) = serde_json::from_reader::<_, devices::Selection>(req.as_reader()) else {
            return reply(req, 400, JSON, "{}");
        };
        return match devices::connect(path, input) {
            Ok(slot) => reply(req, 200, JSON, json!({"slot":slot}).to_string()),
            Err(e) => reply(req, 409, JSON, json!({"error":e}).to_string()),
        };
    }
    let install = req.url() == "/api/install";
    let Ok(DeviceRequest { host }) = serde_json::from_reader(req.as_reader()) else {
        return reply(req, 400, JSON, "{}");
    };
    if (install && host.is_none())
        || host
            .as_deref()
            .is_some_and(|h| devices::trusted(h).is_err())
    {
        return reply(req, 400, JSON, r#"{"error":"invalid_route"}"#);
    }
    use std::sync::Mutex;
    static PENDING: Mutex<Vec<Option<String>>> = Mutex::new(Vec::new());
    let mut pending = PENDING.lock().unwrap_or_else(|e| e.into_inner());
    if pending.len() >= 4 || pending.contains(&host) {
        return reply(req, 429, JSON, r#"{"error":"busy"}"#);
    }
    pending.push(host.clone());
    drop(pending);
    let path = path.to_owned();
    std::thread::spawn(move || {
        let result = match (install, host.as_deref()) {
            (true, Some(h)) => pocketcrew_core::node::install_diagnosed(h)
                .map(|_| json!({"ok":true}))
                .map_err(devices::DiscoveryError::Remote),
            (true, None) => Err(devices::DiscoveryError::InvalidRoute),
            (false, route) => {
                devices::discover(&path, route).map(|device| json!({"device":device}))
            }
        };
        PENDING
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .retain(|h| h != &host);
        match result {
            Ok(result) => reply(req, 200, JSON, result.to_string()),
            Err(e) => reply(req, 409, JSON, json!({"error":e}).to_string()),
        }
    });
}
#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum PairAction {
    Invite {
        ip: std::net::IpAddr,
    },
    Join {
        code: String,
        #[serde(default)]
        remember: bool,
    },
    Decide {
        request: String,
        approve: bool,
        #[serde(default)]
        remember: bool,
    },
    Enqueue {
        id: String,
        driver: String,
        prompt: String,
    },
    Authorize {
        id: String,
        driver: String,
    },
    Revoke {
        id: String,
    },
    Startup {
        enabled: bool,
    },
    Stop,
    Forget {
        id: String,
    },
}
fn startup(db: &Path, registry: &Path) -> Option<auto_launch::AutoLaunch> {
    let exe = env::current_exe().ok()?;
    let paths = [exe.to_str()?, db.to_str()?, registry.to_str()?];
    if paths.iter().any(|p| {
        p.chars().any(char::is_control)
            || (cfg!(unix) && p.contains(['%', '"', '\\', '$', '`', '<', '>', '&']))
    }) {
        return None;
    }
    use sha2::{Digest, Sha256};
    let name = format!("PocketCrew-{:x}", Sha256::digest(paths[2]));
    auto_launch::AutoLaunchBuilder::new()
        .set_app_name(&name[..23])
        .set_app_path(paths[0])
        .set_args(&["--db", paths[1], "--slots", paths[2], "--open"])
        .build()
        .ok()
}
fn set_startup(db: &Path, registry: &Path, enabled: bool) -> std::result::Result<(), String> {
    let app = startup(db, registry).ok_or("unsupported")?;
    if enabled { app.enable() } else { app.disable() }.map_err(|_| "login item unavailable")?;
    if app.is_enabled().ok() != Some(enabled) {
        return Err("login item not confirmed".into());
    }
    Ok(())
}
fn pair_action(mut req: Request, pair: &Pairing, slots: &Slots, db: &Path, registry: &Path) {
    const JSON: &str = "application/json; charset=utf-8";
    let Ok(command) = serde_json::from_reader::<_, PairAction>(req.as_reader()) else {
        return reply(req, 400, JSON, r#"{"error":"invalid_request"}"#);
    };
    let ok = |()| json!({"ok":true});
    let status = pair.status();
    let peer = |id: &str| status["peers"].as_array()?.iter().find(|p| p["id"] == id);
    let result = match command {
        PairAction::Invite { ip } => pair.invite(ip).map(|code| json!({"code":code})),
        PairAction::Join { code, remember } => if remember {
            pair.join_saved(code.trim())
        } else {
            pair.join(code.trim())
        }
        .map(ok),
        PairAction::Decide {
            request,
            approve,
            remember,
        } => if remember {
            pair.decide_saved(&request, approve)
        } else {
            pair.decide(&request, approve)
        }
        .map(ok),
        PairAction::Revoke { id } if peer(&id).is_some() => peer_jobs::revoke(registry, &id)
            .and_then(|_| pair.revoke(&id))
            .map(ok),
        PairAction::Authorize { id, driver } if peer(&id).is_some_and(|p| p["role"] == "guest") => {
            peer_jobs::authorize(registry, &id, &driver).map(ok)
        }
        PairAction::Enqueue { id, driver, prompt }
            if peer(&id).is_some_and(|p| {
                p["role"] == "lead"
                    && p["online"] == true
                    && (driver == "diagnostic" || p["driver"] == driver)
            }) =>
        {
            peer_jobs::enqueue(registry, &id, &driver, &prompt)
                .map(|job| json!({"ok":true,"job":job}))
        }
        PairAction::Startup { enabled } if pair.is_primary() => {
            set_startup(db, registry, enabled).map(ok)
        }
        PairAction::Stop => {
            pair.stop();
            Ok(ok(()))
        }
        PairAction::Forget { id } => {
            let current = pair.status();
            if current["phase"] == "linked" && current["peer"]["id"] == id {
                Err("linked".into())
            } else {
                peer_report::forget(slots, &id).map(ok)
            }
        }
        _ => Err("not authorized".into()),
    };
    match result {
        Ok(v) => reply(req, 200, JSON, v.to_string()),
        Err(_) => reply(req, 409, JSON, r#"{"error":"pair_unavailable"}"#),
    }
}

fn respond(
    mut req: Request,
    host: &str,
    db: &Path,
    slots: &mut Slots,
    registry: &Path,
    pair: &Pairing,
) {
    const JSON: &str = "application/json; charset=utf-8";
    if header(&req, "Host") != Some(host) {
        return reply(req, 403, JSON, "{}");
    }
    let asset = if req.method() == &Method::Get {
        match req.url() {
            "/" => Some((
                "text/html; charset=utf-8",
                include_str!("../../web/index.html"),
            )),
            "/screen.css" => Some((
                "text/css; charset=utf-8",
                include_str!("../../web/screen.css"),
            )),
            "/theme.js" => Some((
                "text/javascript; charset=utf-8",
                include_str!("../../web/theme.js"),
            )),
            "/screen.js" => Some((
                "text/javascript; charset=utf-8",
                include_str!("../../web/screen.js"),
            )),
            _ => None,
        }
    } else {
        None
    };
    if let Some((ty, content)) = asset {
        return reply(req, 200, ty, content);
    }
    if header(&req, "X-PocketCrew") != Some("dashboard") {
        return reply(req, 403, JSON, "{}");
    }
    if req.method() == &Method::Get && matches!(req.url(), "/api/environment" | "/api/pair") {
        let result = if req.url() == "/api/environment" {
            bootstrap::environment()
        } else {
            peer_report::status(pair, slots).map(|mut data| {
                data["secondary"] = json!(!pair.is_primary());
                if pair.is_primary() {
                    data["startup"] =
                        json!(startup(db, registry).and_then(|app| app.is_enabled().ok()));
                    data["jobs"] = peer_jobs::list(registry);
                    data["permissions"] = peer_jobs::permissions(registry);
                    data["drivers"] = peer_jobs::drivers();
                } else {
                    let mut snapshot = monitor::read(registry);
                    if snapshot["peers"].is_array() {
                        data["peers"] = snapshot["peers"].take();
                    }
                    data["monitor"] = snapshot;
                }
                data
            })
        };
        return match result {
            Ok(data) => reply(req, 200, JSON, data.to_string()),
            Err(_) => reply(req, 503, JSON, r#"{"error":"unavailable"}"#),
        };
    }
    if req.method() == &Method::Get && req.url() == "/api/devices" {
        return match devices::list(registry) {
            Ok(data) => reply(req, 200, JSON, data.to_string()),
            Err(_) => reply(req, 503, JSON, "{}"),
        };
    }
    if req.method() == &Method::Get && req.url() == "/api/inbox" {
        return match journal::inbox(db) {
            Ok(data) => reply(req, 200, JSON, data.to_string()),
            Err(_) => reply(req, 503, JSON, "{}"),
        };
    }
    if req.method() == &Method::Get && req.url() == "/api/overview" {
        let Ok(rows) = slots.list() else {
            return reply(req, 503, JSON, "{}");
        };
        let project = journal::overview(db);
        let mut body =
            json!({"slots":rows,"project_unavailable":project.is_err(),"project":project.ok()});
        let mut observed = monitor::read(registry);
        let history = monitor::history(registry);
        if let Ok(mut accounts) = monitor::accounts::read(registry) {
            accounts.as_object_mut().unwrap().remove("at");
            body["account_ledger"] = accounts;
        }
        if history.as_array().is_some_and(|rows| !rows.is_empty()) {
            body["quota_history"] = history;
        }
        if observed["accounts_at"].is_number() {
            body["observed_accounts"] = observed["accounts"].take();
            body["accounts_at"] = observed["accounts_at"].take();
            body["accounts_stale"] = observed["accounts_stale"].take();
        }
        match control::summary(registry) {
            Ok(data)
                if data["connections"]
                    .as_array()
                    .is_some_and(|c| !c.is_empty()) =>
            {
                body["connections"] = data["connections"].clone()
            }
            Err(_) => return reply(req, 503, JSON, "{}"),
            _ => {}
        }
        return reply(req, 200, JSON, body.to_string());
    }
    if req.method() != &Method::Post
        || !matches!(
            req.url(),
            "/api/install"
                | "/api/pair"
                | "/api/discover"
                | "/api/connect"
                | "/api/inbox"
                | "/api/slots"
                | "/api/bind"
                | "/api/unbind"
                | "/api/probe"
        )
    {
        return reply(req, 404, JSON, "{}");
    }
    if header(&req, "Origin") != Some(format!("http://{host}").as_str())
        || header(&req, "Content-Type") != Some("application/json")
    {
        return reply(req, 403, JSON, "{}");
    }
    if req.url() == "/api/inbox" {
        if !matches!(req.body_length(), Some(1..=24576)) {
            return reply(req, 413, JSON, "{}");
        }
        let Ok(action) = serde_json::from_reader::<_, OwnerAction>(req.as_reader()) else {
            return reply(req, 400, JSON, "{}");
        };
        return match action.execute(db) {
            Ok(data) => reply(req, 200, JSON, data.to_string()),
            Err(e) if e.starts_with("conflict") || e.contains("already") || e == "unknown task" => {
                reply(
                    req,
                    409,
                    JSON,
                    json!({"error":"conflict","refresh":true}).to_string(),
                )
            }
            Err(_) => reply(req, 400, JSON, r#"{"error":"invalid_action"}"#),
        };
    }
    let max = if req.url() == "/api/pair" {
        65536
    } else {
        2048
    };
    if !matches!(req.body_length(),Some(n) if n>0 && n<=max) {
        return reply(req, 413, JSON, "{}");
    }
    if req.url() == "/api/pair" {
        return pair_action(req, pair, slots, db, registry);
    }
    if matches!(req.url(), "/api/discover" | "/api/connect" | "/api/install") {
        return device_action(req, registry);
    }
    if req.url() != "/api/slots" {
        let Ok(input) = serde_json::from_reader::<_, ConnectionRequest>(req.as_reader()) else {
            return reply(req, 400, JSON, "{}");
        };
        if req.url() == "/api/probe" {
            use std::sync::atomic::{AtomicUsize, Ordering};
            static ACTIVE: AtomicUsize = AtomicUsize::new(0);
            if ACTIVE
                .fetch_update(Ordering::AcqRel, Ordering::Acquire, |n| {
                    (n < 4).then_some(n + 1)
                })
                .is_err()
            {
                return reply(req, 429, JSON, r#"{"error":"Too many probes"}"#);
            }
            let path = registry.to_owned();
            std::thread::spawn(move || {
                operation(req, &path, input);
                ACTIVE.fetch_sub(1, Ordering::AcqRel);
            });
            return;
        }
        return operation(req, registry, input);
    }
    let Ok(input) = serde_json::from_reader::<_, Register>(req.as_reader()) else {
        return reply(req, 400, JSON, "{}");
    };
    match slots.register(&input.provider, input.label.as_deref(), &input.request_id) {
        Ok(slot) => reply(req, 200, JSON, json!({"slot":slot}).to_string()),
        Err(e) if e.starts_with("Label already") => {
            reply(req, 409, JSON, r#"{"error":"duplicate_label"}"#)
        }
        Err(e) if e.contains("unavailable") => reply(req, 503, JSON, "{}"),
        Err(_) => reply(req, 400, JSON, r#"{"error":"invalid_registration"}"#),
    }
}

fn main() -> Result<()> {
    let mut args = env::args_os().skip(1);
    let mut db = None;
    let mut registry = env::var_os("CREW_SLOTS").map(PathBuf::from);
    let mut port: u16 = 47866;
    let mut open = args.len() == 0;
    let mut headless = false;
    let mut fixed_port = false;
    while let Some(flag) = args.next() {
        match flag.to_str() {
            Some("--help") => {
                println!("{USAGE}");
                return Ok(());
            }
            Some("--open") => open = true,
            Some("--headless") => headless = true,
            Some("--port") => {
                fixed_port = true;
                port = args.next().ok_or(USAGE)?.to_str().ok_or(USAGE)?.parse()?;
            }
            Some("--db") => db = Some(PathBuf::from(args.next().ok_or(USAGE)?)),
            Some("--slots") => registry = Some(PathBuf::from(args.next().ok_or(USAGE)?)),
            _ => return Err(USAGE.into()),
        }
    }
    if headless && (open || fixed_port) {
        return Err(USAGE.into());
    }
    let db = if let Some(path) = db {
        path
    } else {
        let dir = env::current_exe()?.with_file_name("data");
        // Never silently switch an existing registry. Standalone executables
        // on read-only media can keep a new workspace under the user home.
        let portable = env::current_exe()?
            .with_file_name(format!("crew-run{}", env::consts::EXE_SUFFIX))
            .is_file();
        if !portable || (!dir.exists() && std::fs::create_dir_all(&dir).is_err()) {
            env::home_dir()
                .ok_or(USAGE)?
                .join(".pocketcrew/data/desk.db")
        } else {
            dir.join("desk.db")
        }
    };
    let reg = registry.unwrap_or_else(|| db.with_file_name("slots.db"));
    if !db.is_absolute() || !reg.is_absolute() || db == reg {
        return Err(USAGE.into());
    }
    let server = if headless {
        None
    } else {
        Some(match Server::http(("127.0.0.1", port)) {
            Ok(server) => server,
            Err(_) if !fixed_port => Server::http(("127.0.0.1", 0))?,
            Err(e) => return Err(e),
        })
    };
    std::fs::create_dir_all(reg.parent().ok_or(USAGE)?)?;
    let mut slots = Slots::open(&reg)?;
    let pair = match Pairing::persistent(&reg) {
        Ok(pair) => pair,
        Err(e) if !headless && e == "peer_registry_busy" => Pairing::default(),
        Err(e) => return Err(e.into()),
    };
    if pair.is_primary() {
        monitor::start(&reg, &pair)?;
    }
    let Some(server) = server else {
        drop(slots);
        println!("PocketCrew headless monitor active. Ctrl+C to close.");
        loop {
            std::thread::park();
        }
    };
    let host = server.server_addr().to_string();
    let url = format!("http://{host}/");
    println!("PocketCrew  {url}\nCtrl+C to close. Idle timeout 15 minutes unless paired.");
    if open {
        let program = if cfg!(target_os = "windows") {
            "explorer.exe"
        } else if cfg!(target_os = "macos") {
            "open"
        } else {
            "xdg-open"
        };
        if Command::new(program).arg(&url).spawn().is_err() {
            eprintln!("Open {url} in your browser.")
        }
    }
    loop {
        if let Some(req) = server.recv_timeout(Duration::from_secs(900))? {
            respond(req, &host, &db, &mut slots, &reg, &pair)
        } else if pair.status()["phase"] != "linked"
            && pair.status()["peers"]
                .as_array()
                .is_none_or(|a| a.is_empty())
        {
            break;
        }
    }
    pair.stop();
    Ok(())
}
