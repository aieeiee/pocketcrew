use crate::{desk::Desk, pressure};
mod relay;
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde_json::{Value, json};
use std::{
    env,
    path::Path,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

const DESK_ID: i64 = 1346585668;

/// A single read-only desk snapshot. Never boots a session, claims work or reads audit/evidence text.
pub fn overview(path: &Path) -> Result<Value, String> {
    snapshot(path, false)
}
pub fn inbox(path: &Path) -> Result<Value, String> {
    snapshot(path, true)
}
fn snapshot(path: &Path, detailed: bool) -> Result<Value, String> {
    const UNAVAILABLE: &str = "desk unavailable";
    if !path.is_absolute() {
        return Err(UNAVAILABLE.into());
    }
    if !path.try_exists().map_err(|_| UNAVAILABLE)? {
        return Ok(if detailed {
            json!({"decisions":[],"requests":[],"outputs":[],"project_id":null})
        } else {
            Value::Null
        });
    }
    let mut db = Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|_| UNAVAILABLE)?;
    db.busy_timeout(Duration::from_millis(800))
        .map_err(|_| UNAVAILABLE)?;
    let tx = db.transaction().map_err(|_| UNAVAILABLE)?;
    let app: i64 = tx
        .query_row("PRAGMA application_id", [], |r| r.get(0))
        .map_err(|_| UNAVAILABLE)?;
    if app != DESK_ID {
        return Err(UNAVAILABLE.into());
    }
    let (raw, written): (String, u64) = tx
        .query_row("SELECT body,written FROM desk WHERE id=1", [], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })
        .map_err(|_| UNAVAILABLE)?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| UNAVAILABLE)?
        .as_secs();
    let desk: Desk = serde_json::from_str(&raw).map_err(|_| UNAVAILABLE)?;
    if detailed {
        let mut out = desk.inbox_snapshot();
        let has_id:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='desk_identity')",[],|r|r.get(0)).map_err(|_|UNAVAILABLE)?;
        out["project_id"] = if has_id {
            let key: String = tx
                .query_row("SELECT opaque_id FROM desk_identity WHERE id=1", [], |r| {
                    r.get(0)
                })
                .map_err(|_| UNAVAILABLE)?;
            json!(key)
        } else {
            Value::Null
        };
        return Ok(out);
    }
    Ok(desk.overview(now.max(written)))
}

pub fn field_limit(field: &str) -> usize {
    match field {
        "title" | "scope" => 160,
        "summary" => 800,
        "next" => 600,
        "reason" | "acceptance" => 1500,
        "evidence" => 3000,
        "body" => 16000,
        "question" | "answer" => 2000,
        _ => 4096,
    }
}

pub struct Journal {
    pub(crate) db: Connection,
    binding: Option<crate::resources::Binding>,
    session: String,
    actor: String,
    role: String,
    ttl: u64,
}

fn message(e: impl std::fmt::Display) -> String {
    e.to_string()
}

impl Journal {
    pub fn open(path: &Path, actor: &str, role: &str, ttl: u64) -> Result<Self, String> {
        if !matches!(role, "lead" | "worker" | "owner") {
            return Err("invalid local desk configuration".into());
        }
        Self::connect(path, actor, role, ttl)
    }

    pub(crate) fn runner(path: &Path, actor: &str, ttl: u64) -> Result<Self, String> {
        Self::connect(path, actor, "runner", ttl)
    }

    fn connect(path: &Path, actor: &str, role: &str, ttl: u64) -> Result<Self, String> {
        if !path.is_absolute() || actor.trim().is_empty() || !(5..=3600).contains(&ttl) {
            return Err("invalid local desk configuration".into());
        }
        let mut db = Connection::open(path).map_err(message)?;
        db.busy_timeout(Duration::from_secs(8)).map_err(message)?;
        let tx = db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(message)?;
        let app: i64 = tx
            .query_row("PRAGMA application_id", [], |r| r.get(0))
            .map_err(message)?;
        if app == 0 {
            let count: i64 = tx
                .query_row("SELECT count(*) FROM sqlite_master", [], |r| r.get(0))
                .map_err(message)?;
            if count != 0 {
                return Err("Choose a separate, empty PocketCrew desk database".into());
            }
            tx.execute_batch("PRAGMA application_id=1346585668;
                CREATE TABLE desk(id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL, written INTEGER NOT NULL);
                CREATE TABLE audit(seq INTEGER PRIMARY KEY, at INTEGER NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL,
                  session TEXT NOT NULL, tool TEXT NOT NULL, request TEXT NOT NULL, args TEXT NOT NULL, reply TEXT NOT NULL,
                  UNIQUE(actor,role,request));").map_err(message)?;
            tx.execute(
                "INSERT INTO desk VALUES(1,?1,0)",
                [serde_json::to_string(&Desk::default()).map_err(message)?],
            )
            .map_err(message)?;
        } else if app != DESK_ID {
            return Err("not a PocketCrew desk database".into());
        }
        tx.execute_batch("CREATE TABLE IF NOT EXISTS desk_identity(id INTEGER PRIMARY KEY CHECK(id=1), opaque_id TEXT NOT NULL);
                          INSERT OR IGNORE INTO desk_identity VALUES(1, lower(hex(randomblob(16))));").map_err(message)?;
        crate::resources::setup(&tx)?;
        let session = tx
            .query_row("SELECT hex(randomblob(16))", [], |r| r.get(0))
            .map_err(message)?;
        tx.commit().map_err(message)?;
        Ok(Self {
            db,
            binding: None,
            actor: actor.into(),
            role: role.into(),
            session,
            ttl,
        })
    }

    pub fn bind_agy(&mut self, binding: crate::resources::Binding) -> Result<(), String> {
        if self.role != "worker" {
            return Err("AGY binding requires worker role".into());
        }
        self.binding = Some(binding);
        Ok(())
    }

    fn events(&self, offset: u64) -> Result<Value, String> {
        let mut stmt=self.db.prepare("SELECT seq,at,actor,role,tool,args,reply FROM audit WHERE seq>?1 ORDER BY seq LIMIT 11").map_err(message)?;
        let mut events = Vec::new();
        let mut rows = stmt.query([offset]).map_err(message)?;
        while let Some(r) = rows.next().map_err(message)? {
            let mut args: Value =
                serde_json::from_str(&r.get::<_, String>(5).map_err(message)?).map_err(message)?;
            if let Some(fields) = args.as_object_mut() {
                fields.remove("identity");
            }
            let reply: Value =
                serde_json::from_str(&r.get::<_, String>(6).map_err(message)?).map_err(message)?;
            events.push(json!({"seq":r.get::<_,u64>(0).map_err(message)?,"at":r.get::<_,u64>(1).map_err(message)?,
                "actor":r.get::<_,String>(2).map_err(message)?,"role":r.get::<_,String>(3).map_err(message)?,
                "tool":r.get::<_,String>(4).map_err(message)?,"task":reply.get("id"),"args":args}));
        }
        let next = if events.len() > 10 {
            events.pop();
            Some(events[9]["seq"].clone())
        } else {
            None
        };
        Ok(json!({"items":events,"next_offset":next}))
    }

    /// Fence peer requests against handover. Keep the desk write lock until the
    /// independent outbox has durably deduplicated this request.
    pub fn peer_job(&mut self, registry: &Path, args: &Value) -> Result<Value, String> {
        let scope = self.db.path().ok_or("missing project")?.to_owned();
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(message)?;
        let (raw, written): (String, u64) = tx
            .query_row("SELECT body,written FROM desk WHERE id=1", [], |r| {
                Ok((r.get(0)?, r.get(1)?))
            })
            .map_err(message)?;
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(message)?
            .as_secs();
        if now < written {
            return Err("clock moved backwards".into());
        }
        let mut desk: Desk = serde_json::from_str(&raw).map_err(message)?;
        desk.apply(
            &self.session,
            &self.actor,
            &self.role,
            now,
            self.ttl,
            "peer_job",
            args,
        )?;
        crate::peer_jobs::submit_once(registry, &scope, args)
    }

    /// Fresh id for a locally initiated mutation. No timer renews lead authority.
    pub fn local(&mut self, tool: &str, args: Value) -> Result<Value, String> {
        self.record_result(None, tool, args)
    }
    pub(crate) fn record_result(
        &mut self,
        registry: Option<&Path>,
        tool: &str,
        mut args: Value,
    ) -> Result<Value, String> {
        let request: String = self
            .db
            .query_row("SELECT hex(randomblob(16))", [], |r| r.get(0))
            .map_err(message)?;
        args["request_id"] = json!(request);
        if let Some(path) = registry {
            return self.routed(path, tool, &args);
        }
        self.call(tool, &args)
    }

    pub fn call(&mut self, tool: &str, args: &Value) -> Result<Value, String> {
        self.perform(tool, args, false)
    }
    pub fn routed(&mut self, registry: &Path, tool: &str, args: &Value) -> Result<Value, String> {
        self.db
            .execute(
                "ATTACH DATABASE ?1 AS roster",
                [registry.to_str().ok_or("invalid registry")?],
            )
            .map_err(crate::distribution::error)?;
        let result = self.perform(tool, args, true);
        self.db
            .execute_batch("DETACH DATABASE roster")
            .map_err(crate::distribution::error)?;
        result
    }
    fn perform(&mut self, tool: &str, args: &Value, routed: bool) -> Result<Value, String> {
        let offset = args["offset"].as_u64().unwrap_or(0);
        if tool == "pressure" && matches!(self.role.as_str(), "lead" | "owner") {
            let repo =
                env::var_os("CREW_REPO").ok_or("set CREW_REPO to the local repository path")?;
            let base = env::var("CREW_BASE")
                .map_err(|_| "set CREW_BASE to a full local Git branch ref")?;
            return pressure::snapshot(Path::new(&repo), &base, offset);
        }
        if tool == "events" {
            return self.events(offset);
        }
        for field in [
            "title",
            "scope",
            "summary",
            "next",
            "reason",
            "evidence",
            "acceptance",
            "body",
            "question",
            "answer",
        ] {
            let max = field_limit(field);
            if args[field]
                .as_str()
                .is_some_and(|v| v.chars().count() > max)
            {
                return Err(format!("{field} exceeds {max} characters"));
            }
        }
        if ["body", "question", "answer"].iter().any(|&field| {
            args[field]
                .as_str()
                .is_some_and(crate::slots::looks_private)
        }) {
            return Err("Do not submit credentials or private keys".into());
        }
        let read = matches!(
            tool,
            "inbox" | "agy_resources" | "status" | "tasks" | "task_get"
        );
        let tx = self
            .db
            .transaction_with_behavior(if read {
                TransactionBehavior::Deferred
            } else {
                TransactionBehavior::Immediate
            })
            .map_err(message)?;
        let (raw, written): (String, u64) = tx
            .query_row("SELECT body,written FROM desk WHERE id=1", [], |r| {
                Ok((r.get(0)?, r.get(1)?))
            })
            .map_err(message)?;
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(message)?
            .as_secs();
        if now < written && !read {
            return Err("clock moved backwards; verify system time".into());
        }
        if tool == "agy_resources" {
            return crate::resources::list(
                &tx,
                now,
                args["account"].as_str(),
                self.role == "owner",
            );
        }
        let now = now.max(written);
        let mut desk: Desk = serde_json::from_str(&raw).map_err(message)?;
        if read {
            return desk.apply(
                &self.session,
                &self.actor,
                &self.role,
                now,
                self.ttl,
                tool,
                args,
            );
        }
        let request = args["request_id"]
            .as_str()
            .filter(|s| !s.trim().is_empty() && s.chars().count() <= 96)
            .ok_or("request_id required")?;
        let encoded = args.to_string();
        let old:Option<(String,String,String,String)>=tx.query_row(
            "SELECT session,tool,args,reply FROM audit WHERE actor=?1 AND role=?2 AND request=?3",
            params![self.actor,self.role,request],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?))).optional().map_err(message)?;
        if let Some((sid, op, input, output)) = old {
            if op != tool || input != encoded {
                return Err("request_id already used for different arguments".into());
            }
            if sid != self.session {
                return Err(
                    "already committed by another session; inspect status or events".into(),
                );
            }
            return Ok(
                json!({"replayed":true,"historical_result":serde_json::from_str::<Value>(&output).map_err(message)?}),
            );
        }
        let allocation = if tool == "task_claim" {
            self.binding
                .as_ref()
                .map(|b| b.check(&tx, now))
                .transpose()?
        } else {
            None
        };
        let route = if routed {
            desk.route(
                &tx,
                &self.session,
                &self.actor,
                &self.role,
                now,
                self.ttl,
                tool,
                args,
            )?
        } else {
            None
        };
        let mut reply = if let Some(reply) = route {
            reply
        } else {
            desk.apply(
                &self.session,
                &self.actor,
                &self.role,
                now,
                self.ttl,
                tool,
                args,
            )?
        };
        if matches!(tool, "task_claim" | "run_wait") && reply.is_null() {
            return Ok(reply);
        }
        if let Some(resource) = allocation {
            reply["resource"] = resource;
        }
        tx.execute(
            "UPDATE desk SET body=?1,written=?2 WHERE id=1",
            params![serde_json::to_string(&desk).map_err(message)?, now],
        )
        .map_err(message)?;
        tx.execute("INSERT INTO audit(at,actor,role,session,tool,request,args,reply) VALUES(?,?,?,?,?,?,?,?)",
            params![now,self.actor,self.role,self.session,tool,request,encoded,reply.to_string()]).map_err(message)?;
        tx.commit().map_err(message)?;
        Ok(reply)
    }
}
