//! Explicit pairing with opt-in, individually revocable saved links.
mod observations;
pub use observations::local_observation;
mod saved;
use saved::Registry;
pub use saved::saved;
use serde::Serialize;
use serde_json::{Value, json};
use std::{
    io::{self, Read, Write},
    net::{IpAddr, Shutdown, SocketAddr, TcpListener, TcpStream},
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

const LIFETIME: u64 = 180;
const MAX_REPORT: usize = 512 * 1024;
const CHUNK: usize = 60 * 1024;
const BAD: &str = "invalid_invitation";
const FAILED: &str = "pairing_unavailable";
const NOISE: &str = "Noise_NNpsk0_25519_ChaChaPoly_BLAKE2s";
type Source = fn() -> Result<Value, String>;

fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}
fn key<const N: usize>() -> Result<[u8; N], String> {
    let mut k = [0; N];
    getrandom::getrandom(&mut k).map_err(|_| FAILED)?;
    Ok(k)
}
fn hex(bytes: &[u8]) -> String {
    use std::fmt::Write;
    bytes.iter().fold(String::new(), |mut out, b| {
        let _ = write!(out, "{b:02x}");
        out
    })
}
fn shared_address(ip: IpAddr) -> bool {
    matches!(ip, IpAddr::V4(a) if matches!(a.octets(), [100, 64..=127, _, _]))
}

fn allowed_address(ip: IpAddr, overlay: Option<&str>) -> bool {
    matches!(ip, IpAddr::V4(a) if a.is_private() || a.is_loopback() || a.is_link_local())
        || (overlay == Some("1") && shared_address(ip))
}

pub(crate) fn lan(ip: IpAddr) -> bool {
    allowed_address(ip, std::env::var("CREW_ALLOW_OVERLAY").ok().as_deref())
}

#[cfg(test)]
#[test]
fn shared_ipv4_range_requires_explicit_overlay() {
    for address in ["100.64.0.0", "100.90.10.12", "100.127.255.255"] {
        let ip = address.parse().unwrap();
        for opt in [None, Some("0"), Some("true"), Some("1 ")] {
            assert!(!allowed_address(ip, opt));
        }
        assert!(allowed_address(ip, Some("1")));
    }
    for address in ["100.63.255.255", "100.128.0.0", "8.8.8.8", "::1"] {
        assert!(!allowed_address(address.parse().unwrap(), Some("1")));
    }
    for address in ["127.0.0.1", "192.168.1.1", "169.254.2.3"] {
        assert!(allowed_address(address.parse().unwrap(), None));
    }
}
struct Invite {
    address: SocketAddr,
    expires: u64,
    key: [u8; 32],
}
impl Invite {
    fn encode(&self) -> String {
        format!("pc1:{}:{}:{}", self.address, self.expires, hex(&self.key))
    }
    fn decode(code: &str) -> Option<Self> {
        let code = code.trim();
        if code.len() > 160 || !code.is_ascii() {
            return None;
        }
        let mut parts = code.strip_prefix("pc1:")?.rsplitn(3, ':');
        let raw = parts.next()?;
        let expires = parts.next()?.parse().ok()?;
        let address: SocketAddr = parts.next()?.parse().ok()?;
        let t = now();
        if raw.len() != 64
            || !raw.bytes().all(|c| c.is_ascii_hexdigit())
            || !lan(address.ip())
            || address.port() < 1024
            || expires <= t
            || expires > t + LIFETIME + 30
        {
            return None;
        }
        let mut key = [0; 32];
        for (n, b) in key.iter_mut().enumerate() {
            *b = u8::from_str_radix(&raw[2 * n..2 * n + 2], 16).ok()?;
        }
        Some(Self {
            address,
            expires,
            key,
        })
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Phase {
    #[default]
    Idle,
    Waiting,
    Joining,
    Pending,
    Confirming,
    Linked,
    Rejected,
    Expired,
    Error,
}

#[derive(Default)]
struct State {
    generation: u64,
    role: Option<&'static str>,
    phase: Phase,
    peer: Option<Value>,
    request: Option<String>,
    decision: Option<bool>,
    remember: bool,
    expires: Option<u64>,
    socket: Option<TcpStream>,
    updated: Option<u64>,
    report: Option<Value>,
}
impl State {
    fn reset(&mut self, phase: Phase) {
        if let Some(socket) = self.socket.take() {
            let _ = socket.shutdown(Shutdown::Both);
        }
        *self = Self {
            generation: self.generation.wrapping_add(1),
            phase,
            ..Default::default()
        };
    }
}

#[derive(Default)]
struct Shared {
    state: Mutex<State>,
    collecting: AtomicBool,
    registry: Option<Registry>,
}

pub struct Pairing {
    shared: Arc<Shared>,
    identity: Source,
    report: Source,
}
impl Default for Pairing {
    fn default() -> Self {
        Self {
            shared: Arc::default(),
            identity: crate::bootstrap::identity,
            report: crate::bootstrap::report,
        }
    }
}
impl Drop for Pairing {
    fn drop(&mut self) {
        self.stop();
        if let Some(reg) = &self.shared.registry {
            reg.close();
        }
    }
}
impl Pairing {
    pub fn reader(&self) -> impl Fn() -> Value + Send + 'static + use<> {
        let shared = Arc::downgrade(&self.shared);
        move || {
            shared
                .upgrade()
                .and_then(|s| s.registry.as_ref().map(|reg| json!(reg.status())))
                .unwrap_or_else(|| json!([]))
        }
    }

    pub fn invite(&self, ip: IpAddr) -> Result<String, String> {
        if !lan(ip)
            || !if_addrs::get_if_addrs()
                .map_err(|_| FAILED)?
                .iter()
                .any(|a| a.ip() == ip)
        {
            return Err("invalid_interface".into());
        }
        let listener = TcpListener::bind((ip, 0)).map_err(|_| FAILED)?;
        listener.set_nonblocking(true).map_err(|_| FAILED)?;
        let ticket = Invite {
            address: listener.local_addr().map_err(|_| FAILED)?,
            expires: now() + LIFETIME,
            key: key()?,
        };
        let code = ticket.encode();
        self.start(ticket, Some(listener), false, None)?;
        Ok(code)
    }
    pub fn join(&self, code: &str) -> Result<(), String> {
        self.start(Invite::decode(code).ok_or(BAD)?, None, false, None)
    }
    pub fn join_saved(&self, code: &str) -> Result<(), String> {
        if self.shared.registry.is_none() {
            return Err(FAILED.into());
        }
        self.start(Invite::decode(code).ok_or(BAD)?, None, true, None)
    }
    pub fn join_saved_expected(&self, code: &str, expected: &str) -> Result<(), String> {
        if self.shared.registry.is_none()
            || expected.len() != 32
            || !expected.bytes().all(|b| b.is_ascii_hexdigit())
        {
            return Err(FAILED.into());
        }
        self.start(
            Invite::decode(code).ok_or(BAD)?,
            None,
            true,
            Some(expected.to_owned()),
        )
    }
    fn start(
        &self,
        ticket: Invite,
        listener: Option<TcpListener>,
        remember: bool,
        expected: Option<String>,
    ) -> Result<(), String> {
        let mut state = self.shared.state.lock().unwrap();
        if !matches!(
            state.phase,
            Phase::Idle | Phase::Rejected | Phase::Expired | Phase::Error
        ) {
            return Err("busy".into());
        }
        let lead = listener.is_some();
        state.reset(if lead { Phase::Waiting } else { Phase::Joining });
        state.role = Some(if lead { "lead" } else { "peer" });
        state.expires = Some(ticket.expires);
        state.remember = remember;
        let job = Session {
            expected,
            shared: self.shared.clone(),
            generation: state.generation,
            deadline: Instant::now()
                + Duration::from_secs(ticket.expires.saturating_sub(now()).min(LIFETIME)),
            identity: self.identity,
            report: self.report,
        };
        if thread::Builder::new()
            .spawn(move || {
                let result = job.run(ticket, listener);
                if let Ok(mut s) = job.state() {
                    let end = if result.is_ok() {
                        Phase::Rejected
                    } else if s.expires.is_some() && Instant::now() >= job.deadline {
                        Phase::Expired
                    } else {
                        Phase::Error
                    };
                    s.reset(end);
                }
            })
            .is_err()
        {
            state.reset(Phase::Error);
            return Err(FAILED.into());
        }
        Ok(())
    }
    pub fn decide(&self, request: &str, approve: bool) -> Result<(), String> {
        let mut s = self.shared.state.lock().unwrap();
        Self::decision(&mut s, request, approve, false)
    }
    pub fn decide_saved(&self, request: &str, approve: bool) -> Result<(), String> {
        if self.shared.registry.is_none() {
            return Err(FAILED.into());
        }
        Self::decision(
            &mut self.shared.state.lock().unwrap(),
            request,
            approve,
            true,
        )
    }
    fn decision(s: &mut State, request: &str, approve: bool, remember: bool) -> Result<(), String> {
        if (approve && s.remember != remember)
            || s.phase != Phase::Pending
            || s.request.as_deref() != Some(request)
            || s.expires.unwrap_or(0) <= now()
        {
            return Err("stale_request".into());
        }
        s.request = None;
        s.decision = Some(approve);
        Ok(())
    }
    pub fn stop(&self) {
        self.shared.state.lock().unwrap().reset(Phase::Idle)
    }
    pub fn status(&self) -> Value {
        let s = self.shared.state.lock().unwrap();
        let peers = self
            .shared
            .registry
            .as_ref()
            .map(Registry::status)
            .unwrap_or_default();
        json!({"remember":s.remember,"peers":peers,"role":s.role,"phase":s.phase,"request":s.request,"peer":s.peer,
            "expires":s.expires,"updated":s.updated})
    }
    pub fn snapshot(&self) -> Option<Value> {
        self.shared.state.lock().unwrap().report.clone()
    }
}

fn invalid() -> io::Error {
    io::ErrorKind::InvalidData.into()
}
fn frame(stream: &mut TcpStream, bytes: &[u8]) -> io::Result<()> {
    stream.write_all(&(bytes.len() as u16).to_be_bytes())?;
    stream.write_all(bytes)
}
fn bounded_read(stream: &mut TcpStream, mut bytes: &mut [u8], deadline: Instant) -> io::Result<()> {
    while !bytes.is_empty() {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(io::ErrorKind::TimedOut.into());
        }
        stream.set_read_timeout(Some(remaining))?;
        let n = stream.read(bytes)?;
        if n == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        bytes = &mut bytes[n..];
    }
    Ok(())
}
fn receive(stream: &mut TcpStream, max: usize) -> io::Result<Vec<u8>> {
    receive_until(stream, max, Instant::now() + Duration::from_secs(5))
}
fn receive_until(stream: &mut TcpStream, max: usize, deadline: Instant) -> io::Result<Vec<u8>> {
    let mut size = [0; 2];
    bounded_read(stream, &mut size, deadline)?;
    let len = u16::from_be_bytes(size) as usize;
    if len == 0 || len > max {
        return Err(invalid());
    }
    let mut data = vec![0; len];
    bounded_read(stream, &mut data, deadline)?;
    Ok(data)
}
struct Channel {
    socket: TcpStream,
    transport: snow::TransportState,
}
impl Channel {
    fn open(mut socket: TcpStream, ticket: &Invite, lead: bool) -> io::Result<Self> {
        // Winsock may inherit listener mode on accepted sockets.
        socket.set_nonblocking(false)?;
        socket.set_nodelay(true)?;
        let limit = Some(Duration::from_secs(5));
        socket.set_read_timeout(limit)?;
        socket.set_write_timeout(limit)?;
        let context = format!(
            "pocketcrew/inventory/v1/{}:{}",
            ticket.address, ticket.expires
        );
        let builder = snow::Builder::new(NOISE.parse().map_err(|_| invalid())?)
            .prologue(context.as_bytes())
            .psk(0, &ticket.key);
        let mut noise = if lead {
            builder.build_responder()
        } else {
            builder.build_initiator()
        }
        .map_err(|_| invalid())?;
        let mut buffer = [0u8; 256];
        for write in [!lead, lead] {
            if write {
                let n = noise
                    .write_message(&[], &mut buffer)
                    .map_err(|_| invalid())?;
                frame(&mut socket, &buffer[..n])?;
            } else {
                let msg = receive(&mut socket, 128)?;
                if noise
                    .read_message(&msg, &mut buffer)
                    .map_err(|_| invalid())?
                    != 0
                {
                    return Err(invalid());
                }
            }
        }
        let transport = noise.into_transport_mode().map_err(|_| invalid())?;
        Ok(Self { socket, transport })
    }
    fn send(&mut self, data: &[u8]) -> io::Result<()> {
        if data.len() > MAX_REPORT {
            return Err(invalid());
        }
        for (i, chunk) in data.chunks(CHUNK).enumerate() {
            let mut plain = Vec::with_capacity(chunk.len() + 1);
            plain.push(u8::from((i + 1) * CHUNK < data.len()));
            plain.extend_from_slice(chunk);
            let mut ciphertext = vec![0; plain.len() + 16];
            let n = self
                .transport
                .write_message(&plain, &mut ciphertext)
                .map_err(|_| invalid())?;
            frame(&mut self.socket, &ciphertext[..n])?;
        }
        Ok(())
    }
    fn read(&mut self, max: usize) -> io::Result<Vec<u8>> {
        self.read_within(max, Duration::from_secs(5))
    }
    fn read_within(&mut self, max: usize, budget: Duration) -> io::Result<Vec<u8>> {
        let deadline = Instant::now() + budget;
        let mut out = Vec::new();
        loop {
            let msg = receive_until(&mut self.socket, CHUNK + 17, deadline)?;
            let mut plain = vec![0; msg.len()];
            let n = self
                .transport
                .read_message(&msg, &mut plain)
                .map_err(|_| invalid())?;
            if n < 2 || out.len() + n - 1 > max || plain[0] > 1 || (plain[0] == 1 && n != CHUNK + 1)
            {
                return Err(invalid());
            }
            out.extend_from_slice(&plain[1..n]);
            if plain[0] == 0 {
                return Ok(out);
            }
        }
    }
}

fn identity(raw: &[u8]) -> io::Result<Value> {
    let value: Value = serde_json::from_slice(raw)?;
    let id = value["id"].as_str().ok_or_else(invalid)?;
    if id.len() != 32 || !id.bytes().all(|c| c.is_ascii_hexdigit()) {
        return Err(invalid());
    }
    let mut out = json!({"id":id});
    for field in ["name", "os", "arch"] {
        let text = value[field].as_str().ok_or_else(invalid)?;
        if text.trim().is_empty() || text.len() > 512 || text.chars().any(char::is_control) {
            return Err(invalid());
        }
        out[field] = json!(text);
    }
    Ok(out)
}

struct Session {
    expected: Option<String>,
    shared: Arc<Shared>,
    generation: u64,
    deadline: Instant,
    identity: Source,
    report: Source,
}
impl Session {
    fn state(&self) -> io::Result<std::sync::MutexGuard<'_, State>> {
        let s = self.shared.state.lock().unwrap();
        if s.generation != self.generation {
            return Err(io::ErrorKind::Interrupted.into());
        }
        Ok(s)
    }

    fn active(&self) -> io::Result<()> {
        if self.state()?.expires.is_some() && Instant::now() >= self.deadline {
            return Err(io::ErrorKind::TimedOut.into());
        }
        Ok(())
    }

    fn handshake(
        &self,
        socket: TcpStream,
        ticket: &Invite,
        lead: bool,
        local: &Value,
    ) -> io::Result<(Channel, Value)> {
        self.state()?.socket = Some(socket.try_clone()?);
        let mut wire = Channel::open(socket, ticket, lead)?;
        // Require an authenticated transport packet (not just the first handshake
        // message) before consuming an invitation or displaying any request.
        let mut intro = local.clone();
        if !lead {
            intro["remember"] = json!(self.state()?.remember);
        }
        let intro = serde_json::to_vec(&intro)?;
        if !lead {
            wire.send(&intro)?
        }
        let raw = wire.read(4096)?;
        let peer = identity(&raw)?;
        if peer["id"] == local["id"] || self.expected.as_deref().is_some_and(|id| peer["id"] != id)
        {
            return Err(invalid());
        }
        if lead {
            self.state()?.remember = serde_json::from_slice::<Value>(&raw)?["remember"] == true;
            wire.send(&intro)?
        }
        Ok((wire, peer))
    }

    fn run(&self, ticket: Invite, listener: Option<TcpListener>) -> io::Result<()> {
        let local = identity(&serde_json::to_vec(
            &(self.identity)().map_err(|_| invalid())?,
        )?)?;
        let lead = listener.is_some();
        let (mut wire, peer) = if let Some(listener) = listener {
            loop {
                self.active()?;
                match listener.accept() {
                    Ok((socket, addr)) if lan(addr.ip()) => {
                        if let Ok(pair) = self.handshake(socket, &ticket, true, &local) {
                            break pair;
                        }
                        self.state()?.socket = None;
                    }
                    Ok(_) => (),
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => (),
                    Err(e) => return Err(e),
                }
                thread::sleep(Duration::from_millis(100));
            }
        } else {
            self.active()?;
            let socket = TcpStream::connect_timeout(&ticket.address, Duration::from_secs(6))?;
            self.handshake(socket, &ticket, false, &local)?
        };

        self.active()?;
        {
            let mut s = self.state()?;
            s.peer = Some(peer.clone());
            if lead {
                s.phase = Phase::Pending;
                s.request = Some(hex(&key::<16>().map_err(|_| invalid())?));
            } else {
                s.phase = Phase::Confirming
            }
        }
        loop {
            self.active()?;
            let approved = if lead {
                if wire.read(8)? != b"poll" {
                    return Err(invalid());
                }
                self.active()?;
                let decision = self.state()?.decision;
                wire.send(match decision {
                    Some(true) if self.state()?.remember => b"saved",
                    Some(true) => b"allow",
                    Some(false) => b"deny",
                    None => b"wait",
                })?;
                decision
            } else {
                wire.send(b"poll")?;
                match wire.read(8)?.as_slice() {
                    b"saved" if self.state()?.remember => Some(true),
                    b"allow" if !self.state()?.remember => Some(true),
                    b"deny" => Some(false),
                    b"wait" => None,
                    _ => return Err(invalid()),
                }
            };
            match approved {
                Some(true) => break,
                Some(false) => return Ok(()),
                None => thread::sleep(Duration::from_millis(350)),
            }
        }
        self.active()?;
        {
            let mut s = self.state()?;
            if s.remember {
                drop(s);
                return self.enroll(&mut wire, &ticket, &local, &peer, lead);
            }
            s.phase = Phase::Linked;
            s.expires = None;
        }
        if lead {
            self.listen(&mut wire, &peer)
        } else {
            self.publish(&mut wire, &local)
        }
    }

    fn listen(&self, wire: &mut Channel, peer: &Value) -> io::Result<()> {
        loop {
            self.active()?;
            let data = wire.read(MAX_REPORT)?;
            if data != b"ping" {
                let value: Value = serde_json::from_slice(&data)?;
                if value["id"] != peer["id"] {
                    return Err(invalid());
                }
                let mut s = self.state()?;
                s.updated = Some(now());
                s.report = Some(value);
            }
            wire.send(b"ack")?;
        }
    }

    fn sample(&self) -> io::Result<Option<mpsc::Receiver<Result<Value, String>>>> {
        if self.shared.collecting.swap(true, Ordering::AcqRel) {
            return Ok(None);
        }
        let (tx, rx) = mpsc::sync_channel(1);
        let shared = self.shared.clone();
        let report = self.report;
        let generation = self.generation;
        if let Err(err) = thread::Builder::new().spawn(move || {
            let current = shared.state.lock().unwrap().generation == generation;
            if current {
                let _ = tx.send(report());
            }
            shared.collecting.store(false, Ordering::Release);
        }) {
            self.shared.collecting.store(false, Ordering::Release);
            return Err(err);
        }
        Ok(Some(rx))
    }

    fn publish(&self, wire: &mut Channel, local: &Value) -> io::Result<()> {
        let mut next = Instant::now();
        let mut pending = None;
        loop {
            self.active()?;
            if pending.is_none() && Instant::now() >= next {
                pending = self.sample()?;
            }
            let result = pending.as_ref().map(mpsc::Receiver::try_recv);
            let sent = match result {
                Some(Ok(Ok(value))) if value["id"] == local["id"] => {
                    self.active()?;
                    wire.send(&serde_json::to_vec(&value)?)?;
                    pending = None;
                    next = Instant::now() + Duration::from_secs(60);
                    true
                }
                None | Some(Err(mpsc::TryRecvError::Empty)) => {
                    wire.send(b"ping")?;
                    false
                }
                _ => return Err(invalid()),
            };
            if wire.read(8)? != b"ack" {
                return Err(invalid());
            }
            if sent {
                self.state()?.updated = Some(now());
            }
            thread::sleep(Duration::from_secs(1));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const LOOP: IpAddr = IpAddr::V4(std::net::Ipv4Addr::LOCALHOST);
    fn local() -> Result<Value, String> {
        Ok(json!({"id":"a".repeat(32),"name":"test lead","os":"macos","arch":"aarch64"}))
    }
    fn remote() -> Result<Value, String> {
        Ok(
            json!({"id":"b".repeat(32),"name":"test client","os":"linux","arch":"x86_64","hidden":"do not send"}),
        )
    }
    fn sample() -> Result<Value, String> {
        let mut value = remote()?;
        value["inventory"] = json!("x".repeat(3 * CHUNK));
        Ok(value)
    }
    fn endpoint(id: Source, report: Source) -> Pairing {
        Pairing {
            identity: id,
            report,
            shared: Arc::default(),
        }
    }
    fn never() -> Result<Value, String> {
        panic!("unauthorized probe")
    }
    fn wait(pair: &Pairing, phase: &str) {
        let start = Instant::now();
        while pair.status()["phase"] != phase {
            assert!(
                start.elapsed() < Duration::from_secs(12),
                "wanted {phase}, got {:?}",
                pair.status()
            );
            thread::sleep(Duration::from_millis(25));
        }
    }
    #[test]
    fn pinned_guest_rejects_unexpected_lead_before_confirmation() {
        let lead = endpoint(local, never);
        let guest = endpoint(remote, never);
        let ticket = Invite::decode(&lead.invite(LOOP).unwrap()).unwrap();
        guest
            .start(ticket, None, true, Some("c".repeat(32)))
            .unwrap();
        wait(&guest, "error");
        assert!(guest.status()["peer"].is_null());
        assert!(guest.snapshot().is_none());
    }

    #[test]
    fn approved_only_and_revocable() {
        let lead = endpoint(local, never);
        let peer = endpoint(remote, sample);
        let code = lead.invite(LOOP).unwrap();
        assert!(lead.invite(LOOP).is_err());
        peer.join(&code).unwrap();
        wait(&lead, "pending");
        wait(&peer, "confirming");
        assert!(lead.snapshot().is_none());
        assert!(!lead.status().to_string().contains("hidden"));
        assert!(!lead.status().to_string().contains(&code));
        assert!(lead.decide("stale", true).is_err());
        let status = lead.status();
        let request = status["request"].as_str().unwrap();
        lead.decide(request, true).unwrap();
        assert!(lead.decide(request, true).is_err());
        wait(&lead, "linked");
        let start = Instant::now();
        while lead.snapshot().is_none() {
            assert!(start.elapsed() < Duration::from_secs(8));
            thread::sleep(Duration::from_millis(25));
        }
        assert_eq!(lead.snapshot().unwrap(), sample().unwrap());
        assert!(peer.snapshot().is_none());
        lead.stop();
        assert!(lead.snapshot().is_none());
        wait(&peer, "error");
        peer.join(&code).unwrap();
        wait(&peer, "error");
        wait(&lead, "idle");
    }
    #[test]
    fn rejection_requires_fresh_invitation() {
        let lead = endpoint(local, never);
        let peer = endpoint(remote, never);
        peer.join(&lead.invite(LOOP).unwrap()).unwrap();
        wait(&lead, "pending");
        let pending = lead.status();
        let request = pending["request"].as_str().unwrap();
        lead.decide(request, false).unwrap();
        wait(&lead, "rejected");
        wait(&peer, "rejected");
        assert!(lead.snapshot().is_none());
        peer.join(&lead.invite(LOOP).unwrap()).unwrap();
        wait(&lead, "pending");
        assert!(lead.decide(request, true).is_err());
        peer.stop();
        wait(&lead, "error");
    }
    #[test]
    fn invalid_key_cannot_consume_invite() {
        let lead = endpoint(local, never);
        let peer = endpoint(remote, never);
        let code = lead.invite(LOOP).unwrap();
        let mut wrong = Invite::decode(&code).unwrap();
        wrong.key[0] ^= 1;
        peer.join(&wrong.encode()).unwrap();
        wait(&peer, "error");
        wait(&lead, "waiting");
        peer.join(&code).unwrap();
        wait(&lead, "pending");
        lead.stop();
        assert!(lead.status()["peer"].is_null());
    }
    #[test]
    fn expiry_and_route_limits() {
        let mut ticket = Invite {
            address: SocketAddr::new(LOOP, 50000),
            expires: now() - 1,
            key: [0; 32],
        };
        assert!(Invite::decode(&ticket.encode()).is_none());
        ticket.expires = now() + LIFETIME;
        assert!(Invite::decode(&ticket.encode()).is_some());
        for addr in [
            "0.0.0.0:4000",
            "127.0.0.1:22",
            "[::1]:5000",
            "203.0.113.1:5000",
        ] {
            ticket.address = addr.parse().unwrap();
            assert!(Invite::decode(&ticket.encode()).is_none());
        }
        assert!(Invite::decode("pc1:localhost:5000:123:malformed").is_none());
        let lead = endpoint(local, never);
        assert!(lead.invite("0.0.0.0".parse().unwrap()).is_err());
        let listener = TcpListener::bind((LOOP, 0)).unwrap();
        ticket.address = listener.local_addr().unwrap();
        ticket.expires = now();
        lead.start(ticket, Some(listener), false, None).unwrap();
        wait(&lead, "expired");
    }
}
