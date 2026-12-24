use super::*;
use rusqlite::{Connection, params};
const HEARTBEAT_TIMEOUT: Duration = Duration::from_secs(20);
use serde::Deserialize;
use std::{
    collections::BTreeMap,
    fs::OpenOptions,
    path::{Path, PathBuf},
};

pub(super) struct Registry {
    path: PathBuf,
    db: Mutex<Connection>,
    links: Mutex<BTreeMap<String, Arc<Link>>>,
    _exclusive: std::fs::File,
}

#[derive(Serialize, Deserialize)]
struct Record {
    address: SocketAddr,
    secret: [u8; 32],
    lead: bool,
    local: String,
    peer: Value,
}
#[derive(Default)]
struct Live {
    generation: u64,
    disconnects: u64,
    last_disconnect: Option<(u64, &'static str)>,
    last_seen: Option<u64>,
    observation: Value,
    revoked: bool,
    socket: Option<TcpStream>,
    online: bool,
    updated: Option<u64>,
    device: Option<Value>,
    driver: Value,
}
struct Link {
    path: PathBuf,
    record: Record,
    live: Mutex<Live>,
    identity: Source,
    report: Source,
}

fn private(path: &Path) -> io::Result<std::fs::File> {
    if path.is_symlink() {
        return Err(invalid());
    }
    let mut opts = OpenOptions::new();
    opts.read(true).write(true).create(true).truncate(false);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let file = opts.open(path)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if file.metadata()?.permissions().mode() & 0o077 != 0 {
            return Err(invalid());
        }
    }
    Ok(file)
}
impl Pairing {
    pub fn is_primary(&self) -> bool {
        self.shared.registry.is_some()
    }
    pub fn persistent(registry: &Path) -> Result<Self, String> {
        let mut pair = Self::default();
        pair.restore(registry).map_err(|err| {
            if err.kind() == io::ErrorKind::WouldBlock {
                "peer_registry_busy".to_string()
            } else {
                FAILED.to_string()
            }
        })?;
        Ok(pair)
    }
    fn restore(&mut self, path: &Path) -> io::Result<()> {
        let guard = private(&path.with_extension("peers.lock"))?;
        fs2::FileExt::try_lock_exclusive(&guard)
            .map_err(|_| io::Error::from(io::ErrorKind::WouldBlock))?;
        let location = path.with_extension("peers.sqlite");
        drop(private(&location)?);
        let db = Connection::open(location).map_err(io::Error::other)?;
        db.execute_batch("PRAGMA secure_delete=ON; CREATE TABLE IF NOT EXISTS links(id TEXT PRIMARY KEY, record TEXT NOT NULL) STRICT;").map_err(io::Error::other)?;
        let records = db
            .prepare("SELECT record FROM links")
            .map_err(io::Error::other)?
            .query_map([], |row| row.get::<_, String>(0))
            .map_err(io::Error::other)?
            .collect::<rusqlite::Result<Vec<_>>>()
            .map_err(io::Error::other)?;
        let registry = Registry {
            path: path.into(),
            db: Mutex::new(db),
            _exclusive: guard,
            links: Mutex::default(),
        };
        Arc::get_mut(&mut self.shared).ok_or_else(invalid)?.registry = Some(registry);
        for rec in records {
            let record: Record = serde_json::from_str(&rec)?;
            if shared_address(record.address.ip()) && !lan(record.address.ip()) {
                continue;
            }
            self.shared.registry.as_ref().unwrap().install(
                record,
                false,
                self.identity,
                self.report,
            )?;
        }
        Ok(())
    }
    pub fn revoke(&self, id: &str) -> Result<(), String> {
        let reg = self.shared.registry.as_ref().ok_or(FAILED)?;
        let mut links = reg.links.lock().unwrap();
        let link = links.get(id).ok_or(FAILED)?;
        reg.db
            .lock()
            .unwrap()
            .execute("DELETE FROM links WHERE id=?1", [id])
            .map_err(|_| FAILED)?;
        link.stop();
        links.remove(id);
        Ok(())
    }
}

impl Registry {
    pub(super) fn close(&self) {
        for link in self.links.lock().unwrap().values() {
            link.stop()
        }
    }
    pub(super) fn status(&self) -> Vec<Value> {
        self.links
            .lock()
            .unwrap()
            .values()
            .map(|link| {
                let mut row = link.record.peer.clone();
                let live = link.live.lock().unwrap();
                row["role"] = json!(if link.record.lead { "lead" } else { "guest" });
                let online = live.online
                    && live.last_seen.is_some_and(|seen| {
                        now()
                            .checked_sub(seen)
                            .is_some_and(|age| age <= HEARTBEAT_TIMEOUT.as_secs() + 2)
                    });
                row["online"] = json!(online);
                row["disconnects"] = json!(live.disconnects);
                if let Some((at, reason)) = live.last_disconnect {
                    row["last_disconnect"] = json!({"at":at,"reason":reason});
                }
                row["connection_generation"] = json!(live.generation);
                row["last_seen"] = json!(live.last_seen);
                let mut observation = live.observation.clone();
                if observation.is_object()
                    && (!online
                        || now()
                            .saturating_sub(observation["sampled_at"].as_u64().unwrap_or_default())
                            > 150)
                {
                    observation["stale"] = json!(true);
                }
                row["observation"] = observation;
                row["updated"] = json!(live.updated);
                row["driver"] = if online {
                    live.driver.clone()
                } else {
                    Value::Null
                };
                if online && let Some(device) = &live.device {
                    row["device"] = device.clone()
                }
                row
            })
            .collect()
    }

    fn install(
        &self,
        mut record: Record,
        new: bool,
        id_fn: Source,
        report: Source,
    ) -> io::Result<()> {
        record.peer = identity(&serde_json::to_vec(&record.peer)?)?;
        let id = record.peer["id"].as_str().ok_or_else(invalid)?.to_string();
        let mut links = self.links.lock().unwrap();
        if links.contains_key(&id)
            || !lan(record.address.ip())
            || record.address.port() < 1024
            || id == record.local
        {
            return Err(invalid());
        }
        if new {
            self.db
                .lock()
                .unwrap()
                .execute(
                    "INSERT INTO links VALUES(?1,?2)",
                    params![&id, serde_json::to_string(&record)?],
                )
                .map_err(io::Error::other)?;
        }
        let link = Arc::new(Link {
            record,
            path: self.path.clone(),
            identity: id_fn,
            report,
            live: Mutex::default(),
        });
        let task = link.clone();
        if let Err(err) = thread::Builder::new().spawn(move || task.run()) {
            if new {
                let _ = self
                    .db
                    .lock()
                    .unwrap()
                    .execute("DELETE FROM links WHERE id=?1", [&id]);
            }
            return Err(err);
        }
        links.insert(id, link);
        Ok(())
    }
}

impl Session {
    pub(super) fn enroll(
        &self,
        wire: &mut Channel,
        ticket: &Invite,
        local: &Value,
        peer: &Value,
        lead: bool,
    ) -> io::Result<()> {
        let registry = self.shared.registry.as_ref().ok_or_else(invalid)?;
        let secret = if lead {
            let secret = key::<32>().map_err(|_| invalid())?;
            wire.send(&secret)?;
            if wire.read(16)? != b"ready" {
                return Err(invalid());
            }
            secret
        } else {
            let secret: [u8; 32] = wire.read(32)?.try_into().map_err(|_| invalid())?;
            if registry
                .links
                .lock()
                .unwrap()
                .contains_key(peer["id"].as_str().ok_or_else(invalid)?)
            {
                return Err(invalid());
            }
            wire.send(b"ready")?;
            if wire.read(16)? != b"registered" {
                return Err(invalid());
            }
            secret
        };
        self.active()?;
        let mut state = self.state()?;
        registry.install(
            Record {
                secret,
                address: ticket.address,
                lead,
                local: local["id"].as_str().ok_or_else(invalid)?.into(),
                peer: peer.clone(),
            },
            true,
            self.identity,
            self.report,
        )?;
        if lead {
            wire.send(b"registered")?;
        }
        state.reset(Phase::Idle);
        Ok(())
    }
}

/// Minimal metadata only. Do not expose transport credentials to MCP.
pub fn saved(path: &Path) -> Result<Vec<Value>, String> {
    let file = path.with_extension("peers.sqlite");
    if !file.exists() {
        return Ok(vec![]);
    }
    if file.is_symlink() {
        return Err(FAILED.into());
    }
    let db = Connection::open_with_flags(file, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|_| FAILED)?;
    let mut query=db.prepare("SELECT id,json_extract(record,'$.peer.name'),json_extract(record,'$.lead') FROM links ORDER BY id").map_err(|_|FAILED)?;
    query.query_map([],|r|Ok(json!({"id":r.get::<_,String>(0)?,"name":r.get::<_,String>(1)?,"role":if r.get::<_,bool>(2)?{"lead"}else{"guest"}}))).map_err(|_|FAILED)?.collect::<rusqlite::Result<_>>().map_err(|_|FAILED.into())
}
impl Link {
    fn active(&self) -> io::Result<std::sync::MutexGuard<'_, Live>> {
        let live = self.live.lock().unwrap();
        if live.revoked {
            return Err(invalid());
        }
        Ok(live)
    }
    fn stop(&self) {
        let mut live = self.live.lock().unwrap();
        live.revoked = true;
        if let Some(socket) = live.socket.take() {
            let _ = socket.shutdown(Shutdown::Both);
        }
    }
    fn run(&self) {
        let mut attempts = 0u32;
        while self.active().is_ok() {
            let started = Instant::now();
            let result = self.connect();
            {
                let mut state = self.live.lock().unwrap();
                if state.online
                    && !state.revoked
                    && let Err(error) = result
                {
                    let reason = match error.kind() {
                        io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock => "timeout",
                        io::ErrorKind::UnexpectedEof
                        | io::ErrorKind::ConnectionReset
                        | io::ErrorKind::BrokenPipe => "closed",
                        io::ErrorKind::InvalidData => "invalid_report",
                        _ => "transport",
                    };
                    state.last_disconnect = Some((now(), reason));
                    state.disconnects = state.disconnects.saturating_add(1);
                }
                if state.online && started.elapsed() >= Duration::from_secs(30) {
                    attempts = 0;
                }
                state.online = false;
                state.socket = None;
                state.driver = Value::Null;
                state.device = None;
                if state.revoked {
                    return;
                }
            }
            let delay = if self.record.lead {
                1
            } else {
                1u64 << attempts.min(4)
            };
            let jitter = key::<1>().map_or(0, |bytes| u64::from(bytes[0]));
            thread::sleep(Duration::from_millis(delay * 1000 + jitter));
            attempts = attempts.saturating_add(1);
        }
    }
    fn connect(&self) -> io::Result<()> {
        let r = &self.record;
        let address = r.address;
        let lead = r.lead;
        let socket = if lead {
            let listener = TcpListener::bind(address)?;
            listener.set_nonblocking(true)?;
            loop {
                drop(self.active()?);
                match listener.accept() {
                    Ok((socket, addr)) if lan(addr.ip()) => break socket,
                    Ok(_) => (),
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => (),
                    Err(e) => return Err(e),
                }
                thread::sleep(Duration::from_millis(150));
            }
        } else {
            TcpStream::connect_timeout(&address, Duration::from_secs(4))?
        };
        self.active()?.socket = Some(socket.try_clone()?);
        let ticket = Invite {
            address,
            key: r.secret,
            expires: 0,
        };
        let mut wire = Channel::open(socket, &ticket, lead)?;
        let local = (self.identity)().map_err(|_| invalid())?;
        if local["id"] != r.local {
            return Err(invalid());
        }
        let id = r.peer["id"].as_str().ok_or_else(invalid)?;
        if !lead {
            wire.send(r.local.as_bytes())?;
        }
        if wire.read(32)? != id.as_bytes() {
            return Err(invalid());
        }
        if lead {
            wire.send(r.local.as_bytes())?;
        }
        {
            let mut live = self.active()?;
            live.generation = live.generation.saturating_add(1);
            live.online = true;
            live.last_seen = Some(now());
            if live.observation.is_object() {
                live.observation["stale"] = json!(true);
            }
        }
        if lead {
            self.observe(&mut wire, id)
        } else {
            self.poll(&mut wire, id)
        }
    }
    fn observe(&self, wire: &mut Channel, id: &str) -> io::Result<()> {
        let mut cursor = None;
        let mut receipt: Option<String> = None;
        loop {
            drop(self.active()?);
            let job = crate::peer_jobs::offer(&self.path, id);
            let job = if let Some(ack) = cursor {
                json!({"observe_v1":ack,"job":job,"guardian_v1":true,"guardian_ack":receipt.take(),"activity_v1":true})
            } else {
                job
            };
            wire.send(&serde_json::to_vec(&job)?)?;
            let packet: Value =
                serde_json::from_slice(&wire.read_within(MAX_REPORT, HEARTBEAT_TIMEOUT)?)?;
            if packet["guardian"].is_object() && cursor.is_some() {
                drop(self.active()?);
                receipt =
                    crate::monitor::guardian::receive(&self.path, id, packet["guardian"].clone());
            }
            let mut live = self.active()?;
            live.last_seen = Some(now());
            if packet["observe_v1"] == true {
                cursor.get_or_insert(0u64);
                if !packet["delta"].is_null() {
                    let prior = if cursor == Some(0) {
                        &Value::Null
                    } else {
                        &live.observation
                    };
                    if let Some(sample) = observations::apply(prior, &packet["delta"]) {
                        cursor = sample["seq"].as_u64();
                        live.observation = sample;
                    } else {
                        cursor = Some(0);
                        if live.observation.is_object() {
                            live.observation["stale"] = json!(true);
                        }
                    }
                }
            }
            if !packet["device"].is_null() {
                live.device =
                    crate::peer_report::sanitize(packet["device"].clone(), &self.record.peer);
                if live.device.is_some() {
                    live.updated = Some(now());
                }
            }
            live.driver = json!(packet["driver"].as_str().filter(|d| {
                !d.is_empty()
                    && d.len() <= 32
                    && d.bytes()
                        .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_')
            }));
            if !packet["result"].is_null() {
                crate::peer_jobs::receive(&self.path, id, packet["result"].clone());
            }
            drop(live);
            thread::sleep(Duration::from_secs(2));
        }
    }
    fn poll(&self, wire: &mut Channel, id: &str) -> io::Result<()> {
        let mut previous = Value::Null;
        let mut next_guardian = Instant::now();
        let mut pending = None;
        let mut next = Instant::now();
        loop {
            let mut job: Value =
                serde_json::from_slice(&wire.read_within(MAX_REPORT, HEARTBEAT_TIMEOUT)?)?;
            let ack = job["observe_v1"].as_u64();
            let activity = job["activity_v1"] == true;
            let mut guardian = None;
            if job["guardian_v1"] == true
                && ack.is_some()
                && (Instant::now() >= next_guardian || job["guardian_ack"].is_string())
            {
                guardian =
                    crate::monitor::guardian::offer(&self.path, id, job["guardian_ack"].as_str());
                next_guardian = Instant::now() + Duration::from_secs(12);
            }
            if ack.is_some() {
                job = job["job"].take();
            }
            let mut live = self.active()?;
            live.last_seen = Some(now());
            let result = crate::peer_jobs::execute(&self.path, id, job);
            drop(live);
            let permissions = crate::peer_jobs::permissions(&self.path);
            let driver = permissions.get(id).cloned().unwrap_or(Value::Null);
            if pending.is_none() && Instant::now() >= next {
                let (tx, rx) = mpsc::channel();
                let f = self.report;
                let path = self.path.clone();
                thread::Builder::new().spawn(move || {
                    let _ = tx.send(f().map(|mut device| {
                        if let Some(fields) = device.as_object_mut() {
                            fields.insert("capacity".into(), crate::capacity::summary(&path));
                        }
                        device
                    }));
                })?;
                pending = Some(rx);
            }
            let device = match pending.as_ref().map(mpsc::Receiver::try_recv) {
                Some(Ok(value)) => {
                    pending = None;
                    next = Instant::now() + Duration::from_secs(60);
                    value.unwrap_or(Value::Null)
                }
                Some(Err(mpsc::TryRecvError::Disconnected)) => return Err(invalid()),
                _ => Value::Null,
            };
            let mut packet =
                json!({"device":device,"driver":driver,"result":result,"observe_v1":true});
            if let Some(report) = guardian {
                packet["guardian"] = report;
            }
            if let Some(ack) = ack
                && let Some(sample) = observations::current(&self.record.secret, ack, activity)
                && let Some(delta) = observations::changes(&previous, &sample, ack)
            {
                packet["delta"] = delta;
                previous = sample;
            }
            let mut bytes = serde_json::to_vec(&packet)?;
            if bytes.len() > MAX_REPORT {
                packet["device"] = Value::Null;
                bytes = serde_json::to_vec(&packet)?;
            }
            wire.send(&bytes)?;
            self.active()?.updated = Some(now());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn client() -> Result<Value, String> {
        Ok(
            json!({"id":"e".repeat(32),"name":"client","os":"windows","arch":"x86_64","tools":[],"providers":[],"sessions":[]}),
        )
    }
    fn host() -> Result<Value, String> {
        let mut val = client()?;
        val["id"] = json!("f".repeat(32));
        Ok(val)
    }
    fn endpoint(path: &Path, id: Source) -> Pairing {
        let mut pair = Pairing {
            identity: id,
            report: id,
            shared: Arc::default(),
        };
        pair.restore(path).unwrap();
        pair
    }
    fn fixture_account() -> (&'static str, &'static str) {
        if Path::new("agy.weekly").is_file() && !Path::new("codex.weekly").is_file() {
            ("agy", "second@example.invalid")
        } else {
            ("codex", "first@example.invalid")
        }
    }
    fn fixture_reviewer() -> Result<Value, String> {
        let mut v = client()?;
        let account = crate::provider::identity("agy", "second@example.invalid").unwrap();
        v["id"] = json!("d".repeat(32));
        v["name"] = json!("review");
        v["providers"] =
            json!([{"driver":"agy","primary":true,"signed_in":true,"account":&account[..12]}]);
        v["relay_v1"] = json!(true);
        Ok(v)
    }
    fn fixture_worker() -> Result<Value, String> {
        let mut v = client()?;
        let (driver, email) = fixture_account();
        let account = crate::provider::identity(driver, email).unwrap();
        v["providers"] = json!([{"driver":driver,"primary":true,"signed_in":true,"account":&account[..12]},{"driver":driver,"signed_in":true,"account":"123456789abc"}]);
        v["relay_v1"] = json!(true);
        Ok(v)
    }
    #[test]
    #[ignore = "isolated provider fixture started by tools/relay_flow.py"]
    fn relay_fixture() {
        let root = std::env::current_dir().unwrap();
        assert!(root.join("relay-fixture").is_file());
        assert_eq!(
            std::env::home_dir().unwrap().canonicalize().unwrap(),
            root.canonicalize().unwrap().join("home")
        );
        let src = root.join("state").join("slots.db");
        let dest = root.join("guest.db");
        let split = std::env::var("CREW_FIXTURE_LISTEN").ok();
        if split.is_none() {
            crate::slots::Slots::open(&dest).unwrap();
        }
        let guest = split.is_none().then(|| endpoint(&dest, fixture_worker));
        if guest.is_some() {
            crate::peer_jobs::authorize(&dest, &"f".repeat(32), fixture_account().0).unwrap();
        }
        if root.join("guest-invitation").is_file() {
            let invitation = std::fs::read_to_string(root.join("guest-invitation")).unwrap();
            guest
                .as_ref()
                .unwrap()
                .join_saved_expected(&invitation, &"f".repeat(32))
                .unwrap();
            let start = Instant::now();
            while !root.join("stop").is_file() {
                assert!(start.elapsed().as_secs() < 100);
                thread::sleep(Duration::from_millis(250));
            }
            return;
        }
        let lead = endpoint(&src, host);
        let invitation = lead
            .invite(split.as_deref().unwrap_or("127.0.0.1").parse().unwrap())
            .unwrap();
        if let Some(guest) = &guest {
            guest.join_saved(&invitation).unwrap();
        } else {
            std::fs::write(root.join("invitation.new"), invitation).unwrap();
            std::fs::rename(root.join("invitation.new"), root.join("invitation")).unwrap();
        }
        let req = eventually(&lead, |s| s["phase"] == "pending");
        assert_eq!(req["peer"]["id"], "e".repeat(32));
        lead.decide_saved(req["request"].as_str().unwrap(), true)
            .unwrap();
        let _reviewer = if root.join("development-fixture").exists() {
            eventually(&lead, |s| s["peers"][0]["online"] == true);
            let file = root.join("review.db");
            crate::slots::Slots::open(&file).unwrap();
            let second = endpoint(&file, fixture_reviewer);
            crate::peer_jobs::authorize(&file, &"f".repeat(32), "agy").unwrap();
            let invitation = lead.invite("127.0.0.1".parse().unwrap()).unwrap();
            second.join_saved(&invitation).unwrap();
            let req = eventually(&lead, |s| s["phase"] == "pending");
            assert_eq!(req["peer"]["id"], "d".repeat(32));
            lead.decide_saved(req["request"].as_str().unwrap(), true)
                .unwrap();
            Some(second)
        } else {
            None
        };
        let read = lead.reader();
        let start = Instant::now();
        while !root.join("stop").is_file() {
            assert!(start.elapsed().as_secs() < 100);
            let peers = read();
            crate::monitor::store(&src, "peers", &peers).unwrap();
            if guest.is_some() && root.join("revoke").exists() && !root.join("revoked").exists() {
                crate::peer_jobs::authorize(&dest, &"f".repeat(32), "").unwrap();
                std::fs::write(root.join("revoked"), b"").unwrap();
            }
            thread::sleep(Duration::from_millis(250));
        }
    }
    fn eventually(pair: &Pairing, test: impl Fn(&Value) -> bool) -> Value {
        let start = Instant::now();
        loop {
            let s = pair.status();
            if test(&s) {
                return s;
            }
            assert!(start.elapsed().as_secs() < 20, "timed out: {s}");
            thread::sleep(Duration::from_millis(80));
        }
    }
    #[test]
    fn saved_report_survives_a_slow_heartbeat_but_expires_silence() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let ticket = Invite {
            address,
            key: key::<32>().unwrap(),
            expires: 0,
        };
        thread::scope(|scope| {
            let peer = scope.spawn(|| {
                let mut sender =
                    Channel::open(TcpStream::connect(address).unwrap(), &ticket, false).unwrap();
                thread::sleep(Duration::from_millis(5500));
                sender.send(b"ready").unwrap();
                thread::sleep(Duration::from_millis(600));
            });
            let mut receiver = Channel::open(listener.accept().unwrap().0, &ticket, true).unwrap();
            assert_eq!(
                receiver.read_within(MAX_REPORT, HEARTBEAT_TIMEOUT).unwrap(),
                b"ready"
            );
            let error = receiver
                .read_within(MAX_REPORT, Duration::from_millis(100))
                .unwrap_err();
            assert!(matches!(
                error.kind(),
                io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock
            ));
            peer.join().unwrap();
        });
    }
    #[test]
    fn enrollment_requires_consent_then_reconnects_and_revokes() {
        let root = std::env::temp_dir().join(format!("mesh-{}", hex(&key::<16>().unwrap())));
        std::fs::create_dir(&root).unwrap();
        let a = root.join("host.db");
        let b = root.join("guest.db");
        let ip = "127.0.0.1".parse().unwrap();
        {
            let lead = endpoint(&a, host);
            assert_eq!(
                Pairing::persistent(&a).err().as_deref(),
                Some("peer_registry_busy")
            );
            let guest = endpoint(&b, client);
            let code = lead.invite(ip).unwrap();
            guest.join_saved(&code).unwrap();
            let req = eventually(&lead, |s| s["phase"] == "pending");
            assert_eq!(req["remember"], true);
            let id = req["request"].as_str().unwrap();
            assert!(lead.decide(id, true).is_err());
            assert!(saved(&a).unwrap().is_empty());
            lead.decide_saved(id, true).unwrap();
            let linked = eventually(&lead, |s| s["peers"][0]["online"] == true);
            let generation = linked["peers"][0]["connection_generation"]
                .as_u64()
                .unwrap();
            {
                let registry = guest.shared.registry.as_ref().unwrap();
                let links = registry.links.lock().unwrap();
                let link = links.values().next().unwrap();
                let state = link.live.lock().unwrap();
                state
                    .socket
                    .as_ref()
                    .unwrap()
                    .shutdown(Shutdown::Both)
                    .unwrap();
            }
            let restored = eventually(&lead, |s| {
                s["peers"][0]["online"] == true
                    && s["peers"][0]["connection_generation"]
                        .as_u64()
                        .is_some_and(|next| next > generation)
            });
            assert!(restored["peers"][0]["disconnects"].as_u64().unwrap() >= 1);
            assert!(restored["peers"][0]["last_disconnect"]["reason"].is_string());
            assert_eq!(restored["peers"].as_array().unwrap().len(), 1);
            assert_eq!(linked["phase"], "idle");
            assert_eq!(saved(&a).unwrap()[0]["role"], "lead");
            assert_eq!(saved(&b).unwrap()[0]["role"], "guest");
            assert!(!linked.to_string().contains("secret"));
        }
        {
            let lead = endpoint(&a, host);
            let guest = endpoint(&b, client);
            eventually(&lead, |s| s["peers"][0]["online"] == true);
            lead.revoke(&"e".repeat(32)).unwrap();
            eventually(&guest, |s| s["peers"][0]["online"] == false);
            assert!(saved(&a).unwrap().is_empty());
            guest.revoke(&"f".repeat(32)).unwrap();
        }
        std::fs::remove_dir_all(root).unwrap();
    }
}
