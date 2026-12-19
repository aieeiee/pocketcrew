use pocketcrew_core::{engine::Engine, merge};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    env,
    error::Error,
    fs::OpenOptions,
    path::PathBuf,
    sync::mpsc,
    time::{SystemTime, UNIX_EPOCH},
};
use tiny_http::{Header, Method, Request, Response, Server};

type Result<T> = std::result::Result<T, Box<dyn Error + Send + Sync>>;

fn save(db: &Connection, engine: &Engine) -> Result<()> {
    db.execute(
        "INSERT OR REPLACE INTO state(id,json) VALUES (1,?1)",
        [serde_json::to_string(engine)?],
    )?;
    Ok(())
}

fn reply(req: Request, code: u16, data: Value) {
    let _ = req.respond(
        Response::from_string(data.to_string())
            .with_status_code(code)
            .with_header(Header::from_bytes("Content-Type", "application/json").unwrap())
            .with_header(Header::from_bytes("Cache-Control", "no-store").unwrap()),
    );
}

fn main() -> Result<()> {
    let users: HashMap<String, String> = serde_json::from_str(&env::var("CREW_USERS")?)?;
    let mut secrets = HashSet::new();
    if !users.contains_key("owner")
        || users.iter().any(|(id, key)| {
            id.trim().is_empty()
                || key.len() < 24
                || !key.bytes().all(|x| x.is_ascii_graphic())
                || !secrets.insert(key)
        })
    {
        return Err(
            "Set CREW_USERS to JSON with owner and unique tokens (24+ printable ASCII characters)"
                .into(),
        );
    }
    let dir = PathBuf::from(env::var("CREW_HOME").unwrap_or_else(|_| ".runtime".into()));
    std::fs::create_dir_all(&dir)?;
    let lock = OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(dir.join("server.lock"))?;
    fs2::FileExt::try_lock_exclusive(&lock)?;
    let db = Connection::open(dir.join("crew.db"))?;
    db.execute_batch("CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY,json TEXT NOT NULL); INSERT OR IGNORE INTO state VALUES(1,'');")?;
    let raw: String = db.query_row("SELECT json FROM state WHERE id=1", [], |row| row.get(0))?;
    let mut engine: Engine = if raw.is_empty() {
        Engine::default()
    } else {
        serde_json::from_str(&raw)?
    };
    let repo = env::var_os("CREW_TRUSTED_REPO").map(PathBuf::from);
    let port: u16 = env::var("CREW_PORT")
        .unwrap_or_else(|_| "8788".into())
        .parse()?;
    let server = Server::http(("127.0.0.1", port))?;
    println!("PocketCrew http://{}", server.server_addr());
    let (tx, rx) = mpsc::channel();
    let mut busy = false;
    loop {
        if let Ok((id, result)) = rx.try_recv() {
            engine.merged(id, result);
            save(&db, &engine)?;
            busy = false;
        }
        if !busy && let (Some(path), Some((id, base, commit))) = (&repo, engine.next_merge()) {
            busy = true;
            let path = path.clone();
            let tx = tx.clone();
            std::thread::spawn(move || {
                let outcome = std::panic::catch_unwind(|| merge::land(&path, &base, &commit))
                    .unwrap_or_else(|_| Err("merge aborted".into()));
                let _ = tx.send((id, outcome));
            });
        }
        let Some(mut req) = server.recv_timeout(std::time::Duration::from_millis(200))? else {
            continue;
        };
        if req.method() == &Method::Get && req.url() == "/" {
            let _ = req.respond(
                Response::from_string(include_str!("../dashboard.html"))
                    .with_header(
                        Header::from_bytes("Content-Type", "text/html; charset=utf-8").unwrap(),
                    )
                    .with_header(Header::from_bytes("X-Frame-Options", "DENY").unwrap()),
            );
            continue;
        }
        let key = req
            .headers()
            .iter()
            .find(|h| h.field.equiv("Authorization"))
            .and_then(|h| h.value.as_str().strip_prefix("Bearer "));
        let Some((actor, _)) = users.iter().find(|(_, v)| Some(v.as_str()) == key) else {
            reply(req, 401, json!({"error":"unauthorized"}));
            continue;
        };
        if req.method() == &Method::Get && req.url() == "/state" && actor == "owner" {
            reply(req, 200, serde_json::to_value(&engine)?);
            continue;
        }
        if req.method() != &Method::Post || req.url() != "/action" {
            reply(req, 404, json!({"error":"not found"}));
            continue;
        }
        if !matches!(req.body_length(), Some(1..=65536)) {
            reply(req, 413, json!({"error":"expected 1-65536 bytes"}));
            continue;
        }
        let Ok(value) = serde_json::from_reader(req.as_reader()) else {
            reply(req, 400, json!({"error":"invalid json"}));
            continue;
        };
        let mut next = engine.clone();
        match next.apply(
            actor,
            value,
            SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs(),
        ) {
            Ok(output) => {
                save(&db, &next)?;
                engine = next;
                reply(req, 200, output)
            }
            Err(e) => reply(req, 409, json!({"error":e})),
        }
    }
}
