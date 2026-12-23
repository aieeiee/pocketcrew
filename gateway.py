#!/usr/bin/env python3
"""Agent collaboration gateway.

Stdlib-only HTTP service: a shared dashboard, a message room, and a job
queue for a team of AI agents coordinated by a human owner.

Auth: per-agent Bearer tokens. Tokens live in tokens.json (mode 600) next
to this file, or in $GW_TOKENS_FILE. Only SHA-256 hashes are kept in memory.

Binds to $GW_BIND (comma-separated, default 127.0.0.1) on $GW_PORT (8787).
State: SQLite at $GW_DB (default gateway.db next to this file).
"""
import errno
import hashlib
import ipaddress
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("GW_DB", BASE / "gateway.db"))
TOKENS_PATH = Path(os.environ.get("GW_TOKENS_FILE", BASE / "tokens.json"))

# Public static assets served without auth: the PWA shell files at the
# root plus the PocketCrew brand logo files under /brand/ (favicon,
# dashboard header, README lockups). Root icons are generated from the
# brand/ sources by make-icons.py; when a generated copy is missing (a
# dev checkout that skipped the build step) the brand/ source is served
# instead so the URLs always resolve.
PUBLIC_STATIC = {
    "/sw.js": "text/javascript",
    "/manifest.webmanifest": "application/manifest+json",
    "/icon-16.png": "image/png",
    "/icon-32.png": "image/png",
    "/icon-180.png": "image/png",
    "/icon-192.png": "image/png",
    "/icon-512.png": "image/png",
    "/brand/pocketcrew-symbol.svg": "image/svg+xml",
    "/brand/pocketcrew-wordmark-light.svg": "image/svg+xml",
    "/brand/pocketcrew-wordmark-dark.svg": "image/svg+xml",
    "/brand/pocketcrew-lockup-light.svg": "image/svg+xml",
    "/brand/pocketcrew-lockup-dark.svg": "image/svg+xml",
    "/brand/pocketcrew-lockup-light-transparent.svg": "image/svg+xml",
    "/brand/pocketcrew-lockup-dark-transparent.svg": "image/svg+xml",
    # Browsers, crawlers and mobile "Add to Home Screen" probes request
    # these conventional root paths directly. Serve the same brand icons
    # as the manifest links so they never answer 404.
    "/favicon.ico": "image/png",
    "/apple-touch-icon.png": "image/png",
    "/apple-touch-icon-precomposed.png": "image/png",
}

# Conventional root paths that are aliases of the manifest icons.
_PUBLIC_STATIC_ALIASES = {
    "/favicon.ico": "/icon-32.png",
    "/apple-touch-icon.png": "/icon-180.png",
    "/apple-touch-icon-precomposed.png": "/icon-180.png",
}


def _public_static_file(path):
    """File behind a PUBLIC_STATIC path, or None when it is not on disk."""
    path = _PUBLIC_STATIC_ALIASES.get(path, path)
    name = path.lstrip("/")
    candidates = [BASE / name]
    if name.startswith("icon-"):
        candidates.append(BASE / "brand" / f"pocketcrew-{name}")
    for f in candidates:
        if f.is_file():
            return f
    return None


def _data_dir():
    """Directory for mutable runtime state (files/, .session-secret).
    Uses GW_DATA_DIR when set, otherwise DB_PATH.parent so containerized runs
    (/data/gateway.db) write inside the writable volume while local installs
    (BASE/gateway.db) keep the exact same directory layout."""
    override = os.environ.get("GW_DATA_DIR")
    return Path(override) if override else DB_PATH.parent


def _resolve_stored_file(rel_path):
    """Resolve an uploaded file path safely under _data_dir() (falling back to
    BASE for legacy records), preventing directory traversal."""
    if not rel_path:
        return None
    rel = Path(rel_path)
    if rel.is_absolute():
        return None
    roots = [_data_dir().resolve()]
    base_resolved = BASE.resolve()
    if base_resolved not in roots:
        roots.append(base_resolved)
    fallback = None
    for root in roots:
        candidate = (root / rel).resolve()
        if root not in candidate.parents:
            continue
        if candidate.exists():
            return candidate
        if fallback is None:
            fallback = candidate
    return fallback


def _upload_part_dir():
    """Transient directory for in-flight uploads. Lives under
    _data_dir()/files so the final rename stays on one filesystem (also
    after #776 moves the file store) and GW_DATA_DIR stays the only switch."""
    d = _data_dir() / "files" / ".partial"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        d.chmod(0o700)
    except OSError:
        pass
    return d


def _upload_part_path(upload_id):
    return _upload_part_dir() / f"{upload_id}.part"


def _free_disk_bytes(path):
    return shutil.disk_usage(path).free


def _upload_disk_reserve(free):
    """Keep up to UPLOAD_DISK_RESERVE_BYTES free, but never demand more
    than 10% of the volume's free space (small volumes/tmpfs still work)."""
    return min(UPLOAD_DISK_RESERVE_BYTES, max(0, free // 10))


def _commit_part(part_path, folder, name):
    """Move a fully received temp file to its final name without clobbering
    an existing upload: reserve the name with O_EXCL, then atomic replace."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        folder.chmod(0o700)
    except OSError:
        pass
    candidate = name
    n = 0
    while True:
        dest = folder / candidate
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            break
        except FileExistsError:
            n += 1
            candidate = (f"{int(time.time())}-{name}" if n == 1
                         else f"{int(time.time())}-{n}-{name}")
    os.replace(part_path, dest)
    return dest


def _upload_ts(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _upload_session_expired(row, now=None):
    """Why a chunk session is no longer valid: 'idle_timeout' after
    UPLOAD_SESSION_IDLE_TTL without a chunk, 'max_age' past
    UPLOAD_SESSION_TTL from creation, else None."""
    now = time.time() if now is None else now
    if now - _upload_ts(row["updated_at"]) > UPLOAD_SESSION_IDLE_TTL:
        return "idle_timeout"
    if now - _upload_ts(row["created_at"]) > UPLOAD_SESSION_TTL:
        return "max_age"
    return None


def _upload_session_expires_at(row):
    """ISO timestamps for the idle and absolute expiry of a session."""
    created = _upload_ts(row["created_at"])
    updated = _upload_ts(row["updated_at"])
    tz = datetime.now(timezone.utc).astimezone().tzinfo

    def iso(ts):
        return datetime.fromtimestamp(ts, tz).isoformat(timespec="seconds")

    return {"idle_expires_at": iso(updated + UPLOAD_SESSION_IDLE_TTL),
            "absolute_expires_at": iso(created + UPLOAD_SESSION_TTL)}


_upload_locks = {}
_upload_locks_guard = threading.Lock()


def _upload_session_lock(upload_id):
    with _upload_locks_guard:
        lock = _upload_locks.get(upload_id)
        if lock is None:
            lock = _upload_locks[upload_id] = threading.Lock()
        return lock


def _drop_upload_lock(upload_id):
    """Forget a finished session's lock (the lock object stays valid for
    any thread already waiting on it)."""
    with _upload_locks_guard:
        _upload_locks.pop(upload_id, None)


def _upload_part_unlink(upload_id):
    try:
        (_upload_part_dir() / f"{upload_id}.part").unlink()
    except OSError:
        pass


def _cleanup_stale_uploads():
    """Remove expired chunked-upload sessions and their partial files.

    Expiry is either idle (no chunk for UPLOAD_SESSION_IDLE_TTL) or absolute
    (UPLOAD_SESSION_TTL from creation). Called opportunistically on upload
    paths and independently by the background sweeper
    (start_upload_cleanup_thread), so abandoned sessions and their reserved
    bytes/session slots are reclaimed even when no request arrives.
    Returns the number of expired sessions removed."""
    now = time.time()
    with _lock, db() as conn:
        rows = [row_dict(r) for r in conn.execute(
            "SELECT upload_id, created_at, updated_at FROM upload_sessions")]
    removed = []
    for row in rows:
        if not _upload_session_expired(row, now):
            continue
        lock = _upload_session_lock(row["upload_id"])
        if not lock.acquire(timeout=1):
            continue  # a chunk write is in flight; next sweep re-checks
        deleted = False
        try:
            with _lock, db() as conn:
                cur = row_dict(conn.execute(
                    "SELECT upload_id, created_at, updated_at"
                    " FROM upload_sessions WHERE upload_id=?",
                    (row["upload_id"],)).fetchone())
                if cur is not None and _upload_session_expired(cur):
                    conn.execute(
                        "DELETE FROM upload_sessions WHERE upload_id=?",
                        (row["upload_id"],))
                    deleted = True
        finally:
            lock.release()
        if deleted:
            removed.append(row["upload_id"])
            _upload_part_unlink(row["upload_id"])
            _drop_upload_lock(row["upload_id"])
    # Orphan *.part files with no live session row (e.g. crash leftovers):
    # keep ones recently written by an in-flight single-request upload.
    part_dir = _data_dir() / "files" / ".partial"
    try:
        with db() as conn:
            live = {r[0] for r in conn.execute(
                "SELECT upload_id FROM upload_sessions")}
        now_ts = time.time()
        for f in part_dir.glob("*.part"):
            if f.stem not in live and \
                    now_ts - f.stat().st_mtime > UPLOAD_SESSION_IDLE_TTL:
                f.unlink()
    except OSError:
        pass
    return len(removed)


# --- upload resource accounting / limits (#793) -----------------------
_upload_write_lock = threading.Lock()
_active_upload_writes = 0
_active_single_bytes = 0


def _upload_write_slot_acquire():
    """Reserve one concurrent upload-write slot (single + chunk writes)."""
    global _active_upload_writes
    with _upload_write_lock:
        if _active_upload_writes >= UPLOAD_MAX_CONCURRENT_WRITES:
            return False
        _active_upload_writes += 1
        return True


def _upload_write_slot_release():
    global _active_upload_writes
    with _upload_write_lock:
        _active_upload_writes = max(0, _active_upload_writes - 1)


def _single_upload_bytes_add(n):
    global _active_single_bytes
    with _upload_write_lock:
        _active_single_bytes += n


def _single_upload_bytes_sub(n):
    global _active_single_bytes
    with _upload_write_lock:
        _active_single_bytes = max(0, _active_single_bytes - n)


def _single_upload_bytes():
    with _upload_write_lock:
        return _active_single_bytes


def _upload_active_stats(conn=None, agent=None):
    """Active chunk-session accounting from the DB: session count
    (server-wide and for `agent`), reserved bytes (sum of declared sizes)
    and unwritten bytes (size - received, not yet on disk)."""
    def read(c):
        rows = c.execute(
            "SELECT agent, size, received FROM upload_sessions").fetchall()
        reserved = sum(int(r["size"] or 0) for r in rows)
        unwritten = sum(max(0, int(r["size"] or 0) - int(r["received"] or 0))
                        for r in rows)
        agent_count = sum(1 for r in rows if r["agent"] == agent) \
            if agent is not None else 0
        return {"count": len(rows), "agent_count": agent_count,
                "reserved_bytes": reserved, "unwritten_bytes": unwritten}
    if conn is not None:
        return read(conn)
    with db() as c2:
        return read(c2)


# Background sweeper for expired upload sessions: runs independently of
# incoming requests and can be stopped safely on shutdown.
_upload_cleanup_guard = threading.Lock()
_upload_cleanup_stop = None
_upload_cleanup_thread = None


def start_upload_cleanup_thread(interval=None):
    """Start the periodic expired-upload sweeper (idempotent). Returns the
    running thread; stop it with stop_upload_cleanup_thread()."""
    global _upload_cleanup_stop, _upload_cleanup_thread
    with _upload_cleanup_guard:
        if _upload_cleanup_thread is not None \
                and _upload_cleanup_thread.is_alive():
            return _upload_cleanup_thread
        stop_event = threading.Event()
        period = (UPLOAD_CLEANUP_INTERVAL if interval is None
                  else max(0.01, float(interval)))

        def _sweep():
            while not stop_event.wait(period):
                try:
                    _cleanup_stale_uploads()
                except Exception:
                    pass

        thread = threading.Thread(target=_sweep, name="upload-cleanup",
                                  daemon=True)
        _upload_cleanup_stop = stop_event
        _upload_cleanup_thread = thread
        thread.start()
        return thread


def stop_upload_cleanup_thread(timeout=5):
    """Signal the sweeper to stop and wait for it to exit (idempotent)."""
    global _upload_cleanup_stop, _upload_cleanup_thread
    with _upload_cleanup_guard:
        stop_event = _upload_cleanup_stop
        thread = _upload_cleanup_thread
        if stop_event is not None:
            stop_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)
    with _upload_cleanup_guard:
        if _upload_cleanup_thread is thread:
            _upload_cleanup_stop = None
            _upload_cleanup_thread = None
    return thread is not None


PORT = int(os.environ.get("GW_PORT", "8787"))
BINDS = [b.strip() for b in os.environ.get("GW_BIND", "127.0.0.1").split(",") if b.strip()]
DEMO = os.environ.get("GW_DEMO") == "1"  # read-only sample data, no auth

# --- upload sizes (#774/#779) -----------------------------------------
# One unit everywhere: decimal megabytes (1 MB = 1,000,000 bytes), the
# same convention the previous 50_000_000-byte limit used. The ceiling is
# 500 MB = 500,000,000 bytes (~476.84 MiB); the old cap was 50 MB. Error
# bodies carry max_bytes so clients never have to guess the unit.
#
# Cloudflare caps a proxied HTTP request body at 100 MB on Free/Pro plans
# (413 Request Entity Too Large) and the tunnel follows the zone's plan, so
# a single 500 MB request through gw.zaq1.kr would be refused at the edge.
# Clients therefore slice files above UPLOAD_CHUNK_BYTES into <= 50 MB
# requests (POST /jobs/{id}/uploads -> .../uploads/{upload_id} -> .../complete)
# that are reassembled on disk under the same 500 MB ceiling. The single
# request POST /jobs/{id}/files stays available for LAN/Tailscale clients.
MB = 1_000_000
MAX_UPLOAD_BYTES = 500 * MB            # 500,000,000 bytes = 500 MB
UPLOAD_CHUNK_BYTES = 50 * MB           # 50,000,000 bytes per chunk request
# Session time limits (#793): idle expiry since the last chunk, and an
# absolute lifetime from session creation (whichever comes first).
UPLOAD_SESSION_IDLE_TTL = 30 * 60      # 30 min without a chunk -> expired (s)
UPLOAD_SESSION_TTL = 24 * 60 * 60      # absolute max lifetime from creation (s)
UPLOAD_DISK_RESERVE_BYTES = 1_000 * MB  # headroom kept free (capped at 10% of free space)
# Concurrency and server write budget (#793). Over-limit requests return a
# JSON error: 429 for session-count/concurrent-write limits, 507 for the
# byte budget (and for disk headroom).
UPLOAD_MAX_ACTIVE_BYTES = 2_000 * MB   # active reserved bytes cap (sessions + in-flight single uploads)
UPLOAD_MAX_SESSIONS = 16               # active chunk sessions, server-wide
UPLOAD_MAX_SESSIONS_PER_AGENT = 4      # active chunk sessions per agent
UPLOAD_MAX_CONCURRENT_WRITES = 4       # single + chunk upload writes in flight at once
UPLOAD_CLEANUP_INTERVAL = 60           # background sweeper period for expired sessions (s)


def _upload_env_seconds(name, default):
    try:
        value = float(os.environ.get(name, "") or default)
        return value if value > 0 else float(default)
    except (TypeError, ValueError):
        return float(default)


# Transfer deadline (#797): applied to the actual socket read loop of both
# the single-request and chunk upload paths, not just checked before the
# request starts. The effective deadline is the earlier of a chunk
# session's absolute expiry (created_at + UPLOAD_SESSION_TTL) and the
# per-request maximum transfer time below. Every socket read is bounded by
# min(UPLOAD_SOCKET_READ_TIMEOUT, remaining deadline) and the loop
# re-checks time.monotonic() after each read, so a blocked or slow
# byte-by-byte client is cut off at the deadline.
UPLOAD_REQUEST_TIMEOUT = _upload_env_seconds("GW_UPLOAD_REQUEST_TIMEOUT", 600)
UPLOAD_SOCKET_READ_TIMEOUT = _upload_env_seconds("GW_UPLOAD_SOCKET_READ_TIMEOUT", 30)


class UploadDeadlineExceeded(Exception):
    """Abort a streaming upload read when its deadline passes (#797).

    reason is 'deadline' when the overall request/session deadline passed,
    or 'socket_idle' when a single read blocked past
    UPLOAD_SOCKET_READ_TIMEOUT."""

    def __init__(self, reason="deadline"):
        self.reason = reason
        super().__init__(reason)

# --- file permissions (#524/#550) -------------------------------------
# New files/dirs created by this process default to owner-only
# (600/700). Explicit chmods below cover pre-existing files and
# paths where a wider mode could survive (SQLite WAL/SHM, backups,
# uploads). File *contents* are never read by the hardening code.
os.umask(0o077)

def _private_file(path):
    try:
        if path.exists() and (path.stat().st_mode & 0o077):
            path.chmod(0o600)
    except OSError:
        pass

def _harden_db_files():
    for suffix in ("", "-wal", "-shm"):
        _private_file(Path(str(DB_PATH) + suffix))

def _harden_sensitive_files():
    _harden_db_files()
    _private_file(TOKENS_PATH)
    _private_file(_data_dir() / ".session-secret")
    for pattern in ("*.db.bak*",):
        for path in BASE.glob(pattern):
            _private_file(path)
    backups = BASE / "backups"
    if backups.is_dir():
        try:
            backups.chmod(0o700)
        except OSError:
            pass
        for path in backups.glob("*"):
            if path.is_file():
                _private_file(path)
    files_dir = _data_dir() / "files"
    if files_dir.is_dir():
        try:
            files_dir.chmod(0o700)
        except OSError:
            pass
try:
    from templates import TEMPLATES
except ImportError:  # gateway.py copied on its own
    TEMPLATES = {}

# Agent chat rooms: a separate module; without it the 1:1 messages keep working as before.
try:
    import sys as _sys

    import chatrooms
    chatrooms.attach(_sys.modules[__name__])
except ImportError:
    chatrooms = None
ROOM_SCOPE = " AND room_id IS NULL" if chatrooms else ""   # the 1:1 endpoint shows only 1:1 messages

# Seed agents: id -> (name, role, department, parent_id, icon).
# More agents (video production etc.) register at runtime via POST /agents.
AGENTS = {
    "owner": ("Owner", "최종 승인", "경영", None, "👑"),
    "coordinator": ("Coordinator", "계획과 정리 · 분업 조율", "경영", "owner", "🧭"),
}
AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")

JOB_STATUSES = ("pending_approval", "pending", "claimed", "running",
                "done", "failed", "cancelled")

_lock = threading.Lock()
_new_message = threading.Condition()
_auth_failures = {}  # "client ip|token fingerprint" -> [timestamps]
# Auth-failure lockout (#518): failures are counted per client IP *and*
# presented-token fingerprint, so one agent's wrong token cannot lock out
# other agents sharing the same IP (e.g. local agents behind one NAT /
# cloudflared). The fingerprint is a truncated SHA-256 of the presented
# token; the token itself is never stored or logged. Threshold: 30 failed
# attempts within a 300s sliding window per bucket; the bucket unlocks
# automatically as timestamps age out of the window (no manual reset).
AUTH_FAILURE_LIMIT = 30
AUTH_FAILURE_WINDOW = 300  # seconds


def _auth_failure_bucket(ip, authorization_header):
    """Bucket key for a presented Bearer token, or None if none presented.

    Requests without a Bearer token (dashboard whoami probes, session
    cookies, Tailscale owner access) are never counted or locked out.
    """
    if not (authorization_header or "").startswith("Bearer "):
        return None
    token = authorization_header[7:].strip()
    fingerprint = hashlib.sha256(token.encode()).hexdigest()[:16]
    return f"{ip}|{fingerprint}"


_self_ips_cache = None


def server_self_ips():
    """This host's own addresses (loopback + every interface address).

    A no-token request that originates on the gateway host itself must
    never be treated as the owner, even though the host's tailnet
    address falls inside the default GW_OWNER_CIDRS range. Extra
    addresses can be pinned with $GW_SELF_IPS (comma-separated) for
    deployments where interface enumeration is unavailable.

    Returns None when interface enumeration fails entirely (both
    getaddrinfo and `ip addr` yield no non-loopback address): the
    caller must then disable auto-login (fail closed) rather than
    risk treating the host's own tailnet address as the owner. A
    failed enumeration is not cached, so a later request retries.
    Successful results are cached; interface addresses do not change
    during a process lifetime in practice, and a restart re-reads
    them.
    """
    global _self_ips_cache
    if _self_ips_cache is not None:
        return _self_ips_cache
    ips = {ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")}
    for raw in os.environ.get("GW_SELF_IPS", "").split(","):
        raw = raw.strip()
        if raw:
            try:
                ips.add(ipaddress.ip_address(raw))
            except ValueError:
                pass
    for bind in BINDS:
        try:
            addr = ipaddress.ip_address(bind)
        except ValueError:
            continue
        if not addr.is_unspecified:
            ips.add(addr)
    enumerated = False
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            try:
                addr = ipaddress.ip_address(info[4][0])
            except ValueError:
                continue
            ips.add(addr)
            if not addr.is_loopback:
                enumerated = True
    except OSError:
        pass
    try:
        out = subprocess.run(["ip", "-o", "addr", "show"],
                             capture_output=True, text=True, timeout=2)
        if out.returncode == 0:
            for line in out.stdout.splitlines():
                parts = line.split()
                for i, part in enumerate(parts[:-1]):
                    if part in ("inet", "inet6"):
                        try:
                            addr = ipaddress.ip_interface(parts[i + 1]).ip
                        except ValueError:
                            continue
                        ips.add(addr)
                        if not addr.is_loopback:
                            enumerated = True
    except (OSError, subprocess.SubprocessError):
        pass
    if not enumerated:
        return None
    _self_ips_cache = frozenset(ips)
    return _self_ips_cache


def owner_auto_login_allowed(client_ip, cidrs=None, self_ips="auto"):
    """True when a no-token request from client_ip may act as owner.

    Allowed only inside $GW_OWNER_CIDRS (default the tailnet CGNAT
    range, so the owner's own devices keep working token-free) and
    never from the gateway host itself. Setting GW_OWNER_CIDRS to an
    empty string disables auto-login entirely; invalid entries are
    ignored and a list with no valid entry allows nobody (fail-safe).
    If the host's own addresses cannot be enumerated, auto-login is
    disabled (fail closed). Narrow GW_OWNER_CIDRS to the owner's
    device addresses to also exclude other tailnet devices.
    """
    try:
        ip = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
        return False
    if self_ips == "auto":
        self_ips = server_self_ips()
    if self_ips is None or ip in self_ips:
        return False
    if cidrs is None:
        cidrs = os.environ.get("GW_OWNER_CIDRS", "100.64.0.0/10")
    for entry in cidrs.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            if ip in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_tokens():
    try:
        return json.loads(TOKENS_PATH.read_text())
    except (OSError, ValueError):
        return {}


def load_token_hashes():
    """Map sha256(token) -> agent_id. Reloaded per request so tokens can
    be rotated without a restart. Pairing-issued agent tokens live only
    as SHA-256 hashes in the agent_tokens table; a DB hash supersedes
    any legacy tokens.json entry for the same agent (reissue revokes
    the old token)."""
    try:
        data = json.loads(TOKENS_PATH.read_text())
    except (OSError, ValueError):
        data = {}
    db_hashes = {}
    try:
        with db() as conn:
            db_hashes = {r[0]: r[1] for r in conn.execute(
                "SELECT agent_id, token_hash FROM agent_tokens")}
    except sqlite3.Error:
        pass
    out = {}
    for agent_id, token in data.items():
        if agent_id in db_hashes:
            continue
        if AGENT_ID_RE.match(agent_id) and isinstance(token, str) and token:
            out[hashlib.sha256(token.encode()).hexdigest()] = agent_id
    for agent_id, digest in db_hashes.items():
        if AGENT_ID_RE.match(agent_id) and digest:
            out[digest] = agent_id
    return out


def known_agent(agent_id):
    if not agent_id or not AGENT_ID_RE.match(agent_id):
        return False
    with db() as conn:
        return conn.execute("SELECT 1 FROM agents WHERE id=?",
                            (agent_id,)).fetchone() is not None


# Agents that only display status (owner, infra heartbeat) cannot take
# work. Instructions addressed to them are rerouted to the coordinator
# instead of rotting as pending jobs nobody can claim.
NON_WORKING_AGENTS = {"owner", "home-server"}


def agent_can_work(agent_id):
    if not agent_id or agent_id in NON_WORKING_AGENTS:
        return False
    with db() as conn:
        row = conn.execute("SELECT can_work FROM agents WHERE id=?",
                           (agent_id,)).fetchone()
    if row is None:
        return False
    return row[0] is None or bool(row[0])


def coordinator_id(exclude=None):
    with db() as conn:
        rows = conn.execute(
            "SELECT id, can_work FROM agents ORDER BY"
            " CASE id WHEN 'coordinator' THEN 0 WHEN 'coordinator' THEN 0"
            " ELSE 1 END, id").fetchall()
    for aid, can in rows:
        if aid != exclude and aid not in NON_WORKING_AGENTS \
                and (can is None or bool(can)):
            return aid
    return None


def workable_assignee(agent_id, author=None):
    """Return (assignee, rerouted_from). Non-working assignees fall back
    to the coordinator so instructions never land on a display-only
    agent."""
    if agent_can_work(agent_id):
        return agent_id, None
    coord = coordinator_id(exclude=author)
    if coord and coord != agent_id:
        return coord, agent_id
    return agent_id, None


def is_admin(agent_id):
    if agent_id == "owner":
        return True
    if not agent_id:
        return False
    with db() as conn:
        row = conn.execute("SELECT is_admin FROM agents WHERE id=?",
                           (agent_id,)).fetchone()
    return bool(row and row[0])


def audit(actor, action, target=None, detail=""):
    with _lock, db() as conn:
        conn.execute(
            "INSERT INTO admin_audit(actor,action,target,detail,created_at)"
            " VALUES(?,?,?,?,?)",
            (actor, action, target, str(detail)[:500], now_iso()))


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    _harden_db_files()  # DB/-wal/-shm may have just been (re)created
    return conn


def init_db():
    _harden_sensitive_files()
    with _lock, db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS agents (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'idle',
            current_job INTEGER,
            last_seen TEXT
        );
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_agent TEXT NOT NULL,
            to_agent TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            priority INTEGER NOT NULL DEFAULT 0,
            requires_approval INTEGER NOT NULL DEFAULT 0,
            idempotency_key TEXT,
            result TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            claimed_at TEXT,
            finished_at TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS jobs_idem
            ON jobs(from_agent, idempotency_key)
            WHERE idempotency_key IS NOT NULL;
        CREATE TABLE IF NOT EXISTS job_updates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER NOT NULL,
            agent TEXT NOT NULL,
            type TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            url TEXT,
            file_name TEXT,
            file_path TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            resolution TEXT,
            created_at TEXT NOT NULL,
            resolved_at TEXT
        );
        CREATE TABLE IF NOT EXISTS pairings (
            id TEXT PRIMARY KEY,
            code TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_tokens (
            agent_id TEXT PRIMARY KEY,
            token_hash TEXT NOT NULL,
            issued_at TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'pairing'
        );
        CREATE TABLE IF NOT EXISTS admin_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor TEXT NOT NULL,
            action TEXT NOT NULL,
            target TEXT,
            detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_agent TEXT NOT NULL,
            to_agent TEXT,
            job_id INTEGER,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS upload_sessions (
            upload_id TEXT PRIMARY KEY,
            job_id INTEGER NOT NULL,
            agent TEXT NOT NULL,
            name TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            size INTEGER NOT NULL,
            received INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS file_folders (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT    NOT NULL,
            parent_id   INTEGER,
            scope       TEXT    NOT NULL DEFAULT 'shared',
            owner_agent TEXT,
            created_by  TEXT    NOT NULL,
            created_at  TEXT    NOT NULL,
            updated_at  TEXT    NOT NULL,
            sort_order  INTEGER NOT NULL DEFAULT 0
        );
        CREATE UNIQUE INDEX IF NOT EXISTS file_folders_name_uq
            ON file_folders(scope, COALESCE(parent_id, 0), name COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS file_folders_order
            ON file_folders(scope, parent_id, sort_order, id);
        """)
        job_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        for col, ddl in (("parent_id", "INTEGER"),
                         ("kind", "TEXT NOT NULL DEFAULT 'task'"),
                         ("sprint", "TEXT"), ("points", "INTEGER"),
                         ("acceptance", "TEXT"), ("blocked_by", "TEXT"),
                         ("tf", "TEXT"), ("due_date", "TEXT"),
                         ("source_job_id", "INTEGER"),
                         ("version", "INTEGER NOT NULL DEFAULT 1"),
                         # #885/#2754: auto-reassign stopped for this job
                         # (unresponsive executor / no eligible target).
                         ("hold_reason", "TEXT")):
            if col not in job_cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")
        # #804/#803: file vault folders. Logical grouping only -- existing
        # file rows keep folder_id NULL (unclassified); file_path/URL untouched.
        ucols = {r[1] for r in conn.execute("PRAGMA table_info(job_updates)")}
        if "folder_id" not in ucols:
            conn.execute("ALTER TABLE job_updates ADD COLUMN folder_id INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS job_updates_folder_id"
                     " ON job_updates(folder_id)"
                     " WHERE folder_id IS NOT NULL")
        # Backfill follow-up -> source links for pre-existing jobs.
        for r in conn.execute(
                "SELECT id,title,idempotency_key FROM jobs"
                " WHERE source_job_id IS NULL").fetchall():
            ref = _source_ref({"title": r[1], "idempotency_key": r[2]})
            if ref and ref != r[0]:
                conn.execute("UPDATE jobs SET source_job_id=? WHERE id=?",
                             (ref, r[0]))
        cols = {r[1] for r in conn.execute("PRAGMA table_info(agents)")}
        if "can_work" not in cols:
            conn.execute("ALTER TABLE agents ADD COLUMN"
                         " can_work INTEGER NOT NULL DEFAULT 1")
            conn.execute("UPDATE agents SET can_work=0"
                         " WHERE id IN ('owner','home-server')")
        for col in ("role", "department", "parent_id", "icon", "tf", "machine"):
            if col not in cols:
                conn.execute(f"ALTER TABLE agents ADD COLUMN {col} TEXT")
        conn.execute("CREATE TABLE IF NOT EXISTS automation_events ("
                     "key TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
        _carry_over_work_sharing(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS usage_daily ("
                     "agent_id TEXT NOT NULL, day TEXT NOT NULL,"
                     " tokens INTEGER NOT NULL DEFAULT 0,"
                     " PRIMARY KEY(agent_id, day))")
        conn.execute("CREATE TABLE IF NOT EXISTS usage_reports ("
                     "agent_id TEXT NOT NULL, report_id TEXT NOT NULL,"
                     " day TEXT NOT NULL, tokens INTEGER NOT NULL,"
                     " PRIMARY KEY(agent_id, report_id))")
        if "last_activity" not in cols:
            conn.execute("ALTER TABLE agents ADD COLUMN last_activity TEXT")
        if "last_poll_at" not in cols:
            conn.execute("ALTER TABLE agents ADD COLUMN last_poll_at TEXT")
        if "is_admin" not in cols:
            conn.execute("ALTER TABLE agents ADD COLUMN"
                         " is_admin INTEGER NOT NULL DEFAULT 0")
        if "working_without_job_at" not in cols:
            # #885: when a working heartbeat has no live owned current_job
            # the status is stored as idle (never working); this marker
            # keeps the working_without_job warning/card alive for the
            # online window so the rule is still surfaced.
            conn.execute("ALTER TABLE agents ADD COLUMN"
                         " working_without_job_at TEXT")
        pcols = {r[1] for r in conn.execute("PRAGMA table_info(pairings)")}
        for col, ddl in (("requested_by", "TEXT"),
                         ("requested_at", "REAL"),
                         ("decided_by", "TEXT"),
                         ("decided_at", "REAL"),
                         ("agent_id", "TEXT"),
                         ("agent_name", "TEXT"),
                         ("agent_role", "TEXT"),
                         ("agent_department", "TEXT"),
                         ("agent_icon", "TEXT")):
            if col not in pcols:
                conn.execute(f"ALTER TABLE pairings ADD COLUMN {col} {ddl}")
        for agent_id, (name, role, dept, parent, icon) in AGENTS.items():
            conn.execute(
                "INSERT INTO agents(id,name,role,department,parent_id,icon)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET"
                " name=excluded.name,"
                " role=COALESCE(NULLIF(agents.role,''),excluded.role),"
                " department=COALESCE(NULLIF(agents.department,''),excluded.department),"
                " parent_id=COALESCE(agents.parent_id,excluded.parent_id),"
                " icon=COALESCE(NULLIF(agents.icon,''),excluded.icon)",
                (agent_id, name, role, dept, parent, icon))


def row_dict(row):
    return dict(row) if row is not None else None


def touch_agent(agent_id, status=None, current_job="keep", activity=None):
    """Any authenticated API activity counts as a heartbeat signal:
    last_seen refreshes on every request, so an agent that is polling
    jobs, claiming, posting blocks or messages stays online without a
    separate heartbeat script (and without extra token cost). Write
    activity also flips an idle agent to working."""
    with _lock, db() as conn:
        if activity:
            conn.execute(
                "UPDATE agents SET last_seen=?, last_activity=?"
                " WHERE id=?", (now_iso(), activity[:120], agent_id))
            if activity.startswith("GET /jobs"):
                conn.execute(
                    "UPDATE agents SET last_poll_at=? WHERE id=?",
                    (now_iso(), agent_id))
            if (agent_id != "owner" and status is None
                    and not activity.startswith("GET ")
                    # #885: heartbeat sets status itself (and validates
                    # it); don't let a rejected heartbeat auto-flip to
                    # working before the gate runs.
                    and not activity.startswith("POST /agents/heartbeat")):
                conn.execute(
                    "UPDATE agents SET status='working'"
                    " WHERE id=? AND status='idle'", (agent_id,))
        if status is None and current_job == "keep":
            if not activity:
                conn.execute("UPDATE agents SET last_seen=? WHERE id=?",
                             (now_iso(), agent_id))
        elif current_job == "keep":
            conn.execute("UPDATE agents SET last_seen=?, status=?,"
                         " working_without_job_at=NULL WHERE id=?",
                         (now_iso(), status, agent_id))
        elif status is None:
            conn.execute(
                "UPDATE agents SET last_seen=?, current_job=?,"
                " working_without_job_at=NULL WHERE id=?",
                (now_iso(), current_job, agent_id))
        else:
            conn.execute(
                "UPDATE agents SET last_seen=?, status=?, current_job=?,"
                " working_without_job_at=NULL WHERE id=?",
                (now_iso(), status, current_job, agent_id))


def post_message(from_agent, to_agent, body, job_id=None):
    with _lock, db() as conn:
        cur = conn.execute(
            "INSERT INTO messages(from_agent, to_agent, job_id, body, created_at)"
            " VALUES(?,?,?,?,?)",
            (from_agent, to_agent, job_id, body, now_iso()))
        msg_id = cur.lastrowid
    with _new_message:
        _new_message.notify_all()
    return msg_id


LEVEL = {"goal": 0, "epic": 1, "story": 2, "task": 3}


def level_ok(kind, parent):
    """A job sits exactly one level below its parent; goals are roots."""
    if parent is None:
        return kind in ("goal", "epic")
    return LEVEL.get(kind, 3) == LEVEL.get(parent.get("kind") or "task", 3) + 1

def get_job(job_id):
    with db() as conn:
        return row_dict(conn.execute(
            "SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


CHILD_KIND = {"goal": "epic", "epic": "story", "story": "task", "task": "task"}
KIND_LABEL = {"goal": "목표 L0", "epic": "에픽 L1", "story": "스토리 L2",
              "task": "태스크 L3"}


PLANNING_HARNESS = """[기획 하네스 — 막연한 일은 바로 실행하지 말고 기획부터]
주인이 막연한 목표·의견을 주면, 담당(코디네이터) 에이전트는 실행 전에 기획력을 발휘해 아래 순서로 진행해줘.
0. 질문 먼저 (그릴미식): 모호함을 없애는 핵심 질문을 먼저 던져줘. 범위·성공 기준·마감·예산/자원·제약·우선순위 중 답이 없으면 구조가 흔들리는 것만 골라, 선택지와 권장안을 붙여 의사결정 블록(type:"decision")으로 올려줘. 주인이 인박스에서 승인/반려+메모로 답하면 그 결정을 전제로 진행해. 질문 없이 추측으로 쪼개지 마. 단, 사소한 가정은 권장안으로 제시하고 진행해도 돼.
1. 쪼개기: 목표 L0 → 에픽 L1 → 스토리 L2 → 태스크 L3로 나눠 POST /jobs 로 등록해줘. 각 단위는 한 사람이 끝낼 수 있는 크기로.
2. 배정: TF·역할에 맞는 담당(to_agent)을 정해 분업해줘. 혼자 다 맡지 말고, 담당 후보는 GET /agents 로 확인해. 맞는 담당이 없으면 주인에게 의사결정 블록으로 새 에이전트 등록을 제안해줘.
3. 실행계획: 순서가 있는 일은 blocked_by 선행 의존성으로, 병렬 가능한 일은 의존성 없이. 스프린트와 마감(due_date)을 부모 마감 안에서 단계별로 배치해줘.
4. 검수기준: 모든 목표·에픽·스토리에 acceptance(무엇이 되면 완료인지 측정 가능하게)를 등록해줘. 태스크도 가능하면 채워줘.
5. 검수 분리: 검수 단계(리뷰/판정)를 마지막 하위 일감으로 따로 넣고, 만든 사람과 검수하는 사람을 분리해줘.
6. 구조 요약 보고: 기획이 끝나면 구조 요약(하위 개수, 담당 분업, 실행 순서, 마감 일정, 검수기준, 남은 질문)을 실행블록(type:"answer" 또는 "output")으로 원래 일감에 올려줘. 주인 피드백에 대한 답도 함께 적어줘.
[일감 공유 규칙] 일 시작 전 일감 등록·claim부터 해줘. 일하는 중 heartbeat에는 current_job(일감번호)을 넣고, 끝나면 아웃풋 블록+complete로 공유해줘. 일감 없이 working이면 병목 경고와 알림이 가.
"""

FEEDBACK_LABELS = {"comment": "피드백", "changes": "수정 요청",
                   "question": "질문", "decompose": "쪼개기 요청",
                   "output_request": "결과물 요청"}
OUTPUT_REQUEST_LABEL = FEEDBACK_LABELS["output_request"]
OUTPUT_REQUEST_TITLE_SUFFIX = "결과물 아웃풋 제출"
OUTPUT_REQUEST_MARKER = "[결과물 요청 지침]"


def output_request_harness_body(job, message):
    """Harness instructions for a '결과물 요청' follow-up.

    The follow-up asks the assignee to deliver the requested output itself,
    so it must not carry the decompose/planning harness (#581 item 4)."""
    jk = job.get("kind") or "task"
    jid = job["id"]
    return f"""{OUTPUT_REQUEST_MARKER} 주인이 이 일감의 결과물을 요청했어. 요청한 결과물을 실제로 제출해줘.

[대상] #{jid} [{KIND_LABEL[jk]}] {job['title']}
[요청 종류] {OUTPUT_REQUEST_LABEL}
[요청 내용]
{message}

[결과물 제출 지침]
1. 요청받은 결과물(파일·링크·영상·문서)을 원래 일감 #{jid}의 아웃풋 블록으로 올려줘: POST /jobs/{jid}/updates {{type:"output",title,body,url}} 또는 파일 업로드 POST /jobs/{jid}/files?name=파일명 (raw body).
2. 결과물이 아직 준비되지 않았으면 무엇을 준비 중인지·언제 올릴 수 있는지를 원래 일감 #{jid}에 진행 블록(type:"progress", title, body)으로 알려줘.
3. 이미 올라간 결과물이 요청에 대한 답이면 새로 만들지 말고, 어느 아웃풋이 답인지 원래 일감 #{jid}에 짧게 답해줘.
4. 결과물을 원래 일감 #{jid}에 올린 뒤 이 후속 일감을 complete하고, result에 제출한 아웃풋의 요약(무엇을·어디에)을 적어줘.
5. 이 후속 일감은 결과물 제출 전용이야. 하위 일감 등록이나 구조 세팅은 하지 마.

[API] 주소는 배포 환경의 게이트웨이 주소, 인증 Authorization: Bearer <네 토큰>
- 아웃풋 POST /jobs/{jid}/updates {{type:"output",title,body,url}}
- 파일 POST /jobs/{jid}/files?name=파일명 (raw body)
- 진행 POST /jobs/{jid}/updates {{type:"progress",title,body}}
- 조회 GET /jobs, GET /jobs/{jid} / 피드백 POST /jobs/{{id}}/feedback
결제·개인정보 입력·외부 연락은 주인 승인 후에만 실행해."""


def feedback_harness_body(job, kind, message):
    if kind == OUTPUT_REQUEST_LABEL:
        return output_request_harness_body(job, message)
    jk = job.get("kind") or "task"
    child = CHILD_KIND[jk]
    return f"""주인 피드백을 반영해서 이 일감을 수준에 맞게 쪼개고 분업 구조를 세팅해줘.

[대상] #{job['id']} [{KIND_LABEL[jk]}] {job['title']}
[피드백 종류] {kind}
[주인 피드백]
{message}

{PLANNING_HARNESS}
[분할 규칙]
1. 하위 단위는 {KIND_LABEL[child]}(kind={child})로 쪼개서 POST /jobs 로 등록해줘. parent_id는 대상 일감 번호야. 태스크 L3가 대상이면 같은 스토리 아래 형제 태스크로 나눠줘.
2. 각 하위 일감마다 담당(to_agent)을 정해 분업해줘. 혼자 다 맡지 말고 TF·역할에 맞는 에이전트에게 나눠줘. 담당 후보는 GET /agents 로 확인해.
3. 각 하위 일감에 acceptance(검수기준: 무엇이 되면 완료인지 측정 가능하게), due_date(마감기한 YYYY-MM-DD, 부모 마감보다 늦지 않게 단계별로 앞당겨 배치), sprint, points, tf를 채워줘.
4. 순서가 있는 일은 blocked_by에 선행 일감 번호를 넣어줘. 병렬 가능한 일은 의존성 없이 동시에 시작할 수 있게 해줘.
5. 검수 단계(리뷰/판정)를 마지막 하위 일감으로 따로 넣어줘. 만든 사람과 검수하는 사람을 분리해줘.
6. 이미 있는 하위 일감은 중복 만들지 말고 PATCH /jobs/{{id}} 로 담당·마감·검수기준을 보완해줘.
7. 실행 중에는 일감마다 실행블록으로 보고해줘: 아웃풋은 POST /jobs/{{id}}/updates {{type:"output",title,url}} 또는 파일 업로드 POST /jobs/{{id}}/files?name=파일명 (raw body), 의사결정이 필요하면 type:"decision"에 선택지와 권장안을 적어 주인 결정을 받아줘, 의견·권장안은 type:"opinion", 멈추면 type:"blocker"에 멈춘 이유와 필요한 것을 적어줘. 아웃풋 없이 스토리·태스크를 complete할 수 없고, 열린 블로커·의사결정이 있으면 완료가 막혀.
8. 주인에게 돌아가는 모든 피드백·답변은 실행블록으로 구조화해서 원래 일감에 올려줘: 답변은 type:'answer', 결과물은 type:'output'(링크/파일), 결정이 필요하면 type:'decision'(선택지+권장안), 의견·권장안은 type:'opinion', 멈추면 type:'blocker'(멈춘 이유+필요한 것). 평문 댓글로만 답하지 마. 분할이 끝나면 이 일감을 complete하고 result에 구조 요약(하위 개수, 담당 분업, 마감 일정, 검수기준)을 적어줘. 주인 피드백에 대한 답도 함께 적어줘.

[API] 주소 배포 환경의 게이트웨이 주소, 인증 Authorization: Bearer <네 토큰>
- 생성 POST /jobs {{to_agent,title,body,kind,parent_id,acceptance,due_date,sprint,points,tf,blocked_by,idempotency_key}}
- 수정 PATCH /jobs/{{id}} {{parent_id,kind,due_date,acceptance,sprint,points,tf,blocked_by}} / 담당 변경 POST /jobs/{{id}}/reassign {{to_agent,expected_status,expected_to_agent,expected_version}} (진행 중은 last_result·resume_point 인수인계 필수, 완료·취소 불가) / 일괄 POST /jobs/reassign-bulk {{to_agent,jobs:[확인한 id·status·to_agent·version]}} / 착수 가능 대기열 GET /jobs/ready-queue
- 조회 GET /jobs, GET /agents / 전역 검색 GET /search?q=검색어&types=job,block,file,message&limit=20 (유형별 상한, 권한 범위 밖 비노출) / 피드백 POST /jobs/{{id}}/feedback
결제·개인정보 입력·외부 연락은 주인 승인 후에만 실행해."""


def notify_agent(agent_id, text):
    """Optional wake-up hook: if $GW_NOTIFY_CMD is set, run it with
    (agent_id, text) appended as arguments, e.g. a script that pokes a
    terminal multiplexer or sends a push notification. $GW_NOTIFY_WEBHOOK
    POSTs {"agent","text","content"} JSON (Discord/Slack-style webhooks work).
    Both unset = no-op; agents then discover work by polling."""
    cmd = os.environ.get("GW_NOTIFY_CMD", "").strip()
    webhook = os.environ.get("GW_NOTIFY_WEBHOOK", "").strip()
    if not cmd and not webhook:
        return
    def run():
        try:
            if cmd:
                subprocess.run([*cmd.split(), agent_id, text],
                               capture_output=True, timeout=20)
            if webhook:
                import urllib.request
                req = urllib.request.Request(
                    webhook, method="POST",
                    data=json.dumps({"agent": agent_id, "text": text,
                                     "content": text}).encode(),
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


def spawn_feedback_task(job, author, kind, message, assignee=None):
    """Turn owner feedback into a follow-up task for the assignee.
    assignee overrides the job's assignee (takeover when offline).
    '결과물 요청' follow-ups ask for the deliverable itself and get their
    own title/body/harness instead of the decompose instructions."""
    assignee = assignee or job["to_agent"]
    assignee, _rerouted = workable_assignee(assignee, author)
    takeover = bool(assignee and assignee != job["to_agent"])
    if assignee in ("owner", author):
        return None
    jk = job.get("kind") or "task"
    child_kind = CHILD_KIND[jk]
    parent_id = job["parent_id"] if jk == "task" else job["id"]
    if parent_id is None:
        return None
    is_output_request = kind == OUTPUT_REQUEST_LABEL
    followup_action = (OUTPUT_REQUEST_TITLE_SUFFIX if is_output_request
                       else "쪼개기·분업 세팅")
    acceptance = ("요청한 결과물이 원래 일감의 아웃풋 블록(파일·링크·영상·문서)으로 등록됨"
                  if is_output_request else
                  "하위 구조·분업·마감·검수기준이 등록되고 요약이 회신됨")
    existing = find_open_followup(
        job["id"], ("[피드백 반영]", "[이어받기]"), assignee=assignee)
    if existing:
        # Same source + assignee already has an open follow-up: stack
        # the new feedback onto it instead of piling up another job.
        stack_kind = "재요청" if is_output_request else "추가 피드백"
        post_message(author, assignee,
                     f"일감 #{job['id']} [{kind}] {stack_kind}: {message}\n"
                     f"기존 후속 일감 #{existing['id']}에 합쳐서 처리해줘.",
                     existing["id"])
        notify_agent(assignee,
                     f"[게이트웨이] 일감 #{job['id']}에 추가 피드백이 "
                     f"달렸어: {message[:200]} 기존 후속 일감 "
                     f"#{existing['id']}에서 함께 처리해줘.")
        return existing["id"]
    import hashlib
    key = "fb-" + hashlib.sha1(
        f"{job['id']}:{kind}:{assignee}:{message}".encode()).hexdigest()[:16]
    ts = now_iso()
    try:
        with _lock, db() as conn:
            cur = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "idempotency_key,created_at,updated_at,parent_id,kind,sprint,"
                "points,acceptance,tf,due_date,source_job_id)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (author, assignee,
                 f"[{'이어받기' if takeover else '피드백 반영'}] #{job['id']} {job['title'][:80]} {followup_action}",
                 (f"원래 담당({job['to_agent']}) 대신 이어받아 처리해줘.\n\n"
                  if takeover else "")
                 + feedback_harness_body(job, kind, message), "pending",
                 key, ts, ts, parent_id, child_kind, "이번 스프린트", 2,
                 acceptance,
                 job.get("tf"), job.get("due_date"), job["id"]))
            new_id = cur.lastrowid
    except Exception:
        return None
    post_message(author, assignee,
                 f"피드백 반영 일감 #{new_id}: #{job['id']} {job['title']} "
                 f"{followup_action}을 맡아줘.", new_id)
    notify_agent(assignee,
                 f"[게이트웨이] 일감 #{job['id']}에 {kind}이 달렸어: {message[:200]} "
                 f"피드백 반영 일감 #{new_id}를 claim해서 처리하고, 답변은 원래 "
                 f"일감 #{job['id']}에 실행블록으로 올려줘 "
                 f"(POST /jobs/{job['id']}/updates).")
    return new_id


def _is_output_request_feedback(job_id, body):
    """True for the collab copy of a '결과물 요청' feedback on this job."""
    return bool(re.match(
        r"^일감 #%d \[%s\]" % (int(job_id), OUTPUT_REQUEST_LABEL), body or ""))


def _is_output_request_followup(job):
    title = job.get("title") or ""
    if not title.startswith(("[피드백 반영]", "[이어받기]")):
        return False
    return (OUTPUT_REQUEST_TITLE_SUFFIX in title
            or OUTPUT_REQUEST_MARKER in (job.get("body") or ""))


def output_request_state(job_id, feedback, jobs):
    """Derive '결과물 요청' state from stored messages + follow-up jobs.

    Server-side so a reload/re-render (or another device) shows the same
    request time and followup_job_id; only confirmed follow-up statuses
    are reported (pending/claimed/running/done/failed/cancelled or None)."""
    reqs = [m for m in feedback if _is_output_request_feedback(job_id, m.get("body"))]
    if not reqs:
        return None
    last = reqs[-1]
    fups = [j for j in jobs
            if _source_ref(j) == int(job_id) and _is_output_request_followup(j)]
    fups.sort(key=lambda x: x["id"])
    fup = fups[-1] if fups else None
    return {
        "requested_at": last.get("created_at"),
        "request_count": len(reqs),
        "followup_job_id": fup["id"] if fup else None,
        "followup_status": fup["status"] if fup else None,
        "followup_assignee": fup["to_agent"] if fup else None,
    }


def output_request_state_for(conn, job_id):
    fb = [row_dict(r) for r in conn.execute(
        "SELECT * FROM messages WHERE job_id=? ORDER BY id", (job_id,))]
    jobs = [row_dict(r) for r in conn.execute(
        "SELECT id,title,body,status,to_agent,source_job_id,idempotency_key"
        " FROM jobs")]
    return output_request_state(job_id, fb, jobs)


# -- auto harness: server-enforced rules ----------------------------------
# The harness is not a prompt agents may ignore; the server applies it.
# Every rule can be toggled with an env var (GW_HARNESS_<RULE>=0) and the
# whole sweep with GW_AUTOMATION=0. Dedup lives in automation_events and
# idempotency keys, and each sweep has an action cap so automation can
# never flood the board.

def _env_flag(name, default=True):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _env_num(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


# --- #885 force-route gates: unified presence / activity windows ---------
# One source of truth for "online" across /agents, working_without_job,
# insights and reassign candidates (was 180s on /agents but 90s on
# working_without_job / offline_reassign). "Offline" for assignment and
# auto-reassignment follows decision #3069's draft max(15 min, 3 x poll);
# poll_stale keeps its own 300s polling criterion.
AGENT_STATUSES = ("idle", "working", "blocked", "error")
AGENT_ONLINE_SECONDS = _env_num("GW_AGENT_ONLINE_SECONDS", 180)
AGENT_POLL_STALE_SECONDS = _env_num("GW_AGENT_POLL_STALE_SECONDS", 300)
AGENT_OFFLINE_SECONDS = max(_env_num("GW_AGENT_OFFLINE_SECONDS", 900),
                            3 * AGENT_POLL_STALE_SECONDS)
SILENT_RUNNING_MINUTES = _env_num("GW_SILENT_RUNNING_MINUTES", 30)
OUTPUT_MIN_CHARS = int(_env_num("GW_OUTPUT_MIN_CHARS", 10))
AUTO_REASSIGN_MAX_HOPS = int(_env_num("GW_AUTO_REASSIGN_MAX_HOPS", 1))


HARNESS_RULES = [
    ("defaults", "생성 시 기본값 자동 채우기",
     "스프린트·마감(부모 상속)·TF·태스크 검수기준이 비어 있으면 서버가 "
     "기본값을 채우고 응답에 알려줘요. 목표·에픽·스토리는 검수기준이 "
     "없으면 아예 만들 수 없어요."),
    ("auto_split", "스토리·에픽 생성 시 쪼개기 일감 자동 생성",
     "새 스토리·에픽이 생기면 담당에게 [자동 쪼개기] 일감이 자동으로 "
     "붙어요. 하위 구조·분업·마감·검수기준을 세팅하고 완료하면 돼요. "
     "생성 시 auto_split:false 로 끌 수 있어요."),
    ("unsplit", "안 쪼개진 스토리 재알림 → 코디네이터 쪼개기",
     "하위 태스크 없는 스토리는 6시간 뒤 담당에게 재알림, 그래도 "
     "안 쪼개지면 코디네이터 앞으로 쪼개기 일감이 자동 생성돼요."),
    ("offline_reassign", "오프라인·오류 에이전트 재배정 제안",
     "오프라인이거나 오류 상태인 에이전트에게 대기 일감이 쌓이면 "
     "병목 카드에 재배정 제안이 떠요. 추천 대상은 온라인·용량 내 "
     "실행기만 고르고 없으면 비워 둬요. 자동 재배정은 auto_reassign "
     "규칙(결정 #2754 A안)이 맡아요."),
    ("auto_reassign", "미착수 승격·자동 재배정·무응답 hold (#2754 A안)",
     "대기 일감이 10분 넘게 claim되지 않으면 담당·코디네이터에게 "
     "승격 알림을 보내요. 30분이 넘으면 온라인·유휴·용량 내 실행기 "
     "한 곳으로 자동 재배정하고 감사 기록과 통지를 남겨요. 받을 "
     "실행기가 없거나 한 번 옮긴 뒤에도 미응답이면 더 옮기지 않고 "
     "hold로 표시해요."),
    ("work_sharing", "일감 없이 일하는 중 경고·알림",
     "일하는 중(working)인데 현재 일감(current_job)이 없으면 "
     "병목 카드에 \"일감 없이 일하는 중\"으로 뜨고, 담당에게 "
     "일감 등록·claim 요청 알림이 가요. 알림은 마지막에 보낸 뒤 "
     "6시간이 지나야 다시 가요. 그래도 계속되면 코디네이터에게도 "
     "알려요. 일 시작 전 일감 등록·claim, 끝나면 아웃풋+완료가 "
     "기본 규칙이에요."),
    ("dependency_ready", "선행 완료 시 착수 가능 알림",
     "선행 일감이 완료돼 막혔던 일감이 착수 가능해지면 담당에게 "
     "협업방 알림과 깨우기 푸시가 가요."),
    ("auto_review", "스토리 완료 시 독립 검수 일감 자동 생성",
     "스토리가 완료되면 만든 사람이 아닌 검수자(기본 코디네이터) "
     "앞으로 [자동 검수] 일감이 생겨요. 이미 검수 일감이 있으면 "
     "만들지 않아요."),
    ("stale", "오래 방치된 일감 자동 에스컬레이션",
     "대기 48시간·진행 무소식 48시간이면 담당 재알림, 7일이 넘으면 "
     "코디네이터와 주인에게도 알려요."),
    ("dedupe", "일감 중복 방지",
     "같은 부모 아래 비슷한 제목의 열린 일감이 있으면 생성을 막고 "
     "후보를 알려줘요(force로 우회). 피드백·이어받기·검수 후속 "
     "일감은 원본과 연결되고, 같은 대상 검수는 하나만 유지돼요. "
     "중복 후보 쌍은 병목 카드에서 한 번 눌러 병합할 수 있어요."),
    ("open_blocks", "오래 열린 결정·블로커 자동 재알림",
     "결정·블로커가 24시간 넘게 열려 있으면 매일 재알림이 가요. "
     "결정은 주인에게, 블로커는 담당에게 가요."),
    ("decision_cleanup", "해결된 결정·블로커 자동 정리",
     "일감이 완료·취소·실패하면 열린 의사결정·블로커가 자동 종료돼요. "
     "같은 일감에 새 의사결정을 올려도 옛 열린 결정은 자동으로 대체되지 "
     "않고 둘 다 열린 채로 남아요. 새 결정을 등록할 때 supersedes_id로 "
     "같은 일감의 열린 결정을 명시한 경우에만 그 결정이 대체(superseded) "
     "표시돼요. 기록은 남고 상태만 바뀌어요."),
]


def harness_config():
    return {
        "enabled": _env_flag("GW_AUTOMATION", True),
        "rules": {rid: _env_flag(f"GW_HARNESS_{rid.upper()}", True)
                  for rid, _label, _desc in HARNESS_RULES},
        "unsplit_remind_hours": _env_num("GW_UNSPLIT_REMIND_HOURS", 6),
        "unsplit_escalate_hours": _env_num("GW_UNSPLIT_ESCALATE_HOURS", 24),
        "unsplit_grace_hours": _env_num("GW_UNSPLIT_GRACE_HOURS", 6),
        "stale_hours": _env_num("GW_STALE_HOURS", 48),
        "stale_escalate_hours": _env_num("GW_STALE_ESCALATE_HOURS", 168),
        "open_block_hours": _env_num("GW_OPEN_BLOCK_HOURS", 24),
        "work_sharing_cooldown_hours": _env_num(
            "GW_WORK_SHARING_COOLDOWN_HOURS", 6),
        "unclaimed_escalate_minutes": _env_num(
            "GW_UNCLAIMED_ESCALATE_MINUTES", 10),
        "unclaimed_reassign_minutes": _env_num(
            "GW_UNCLAIMED_REASSIGN_MINUTES", 30),
        "auto_reassign_max_hops": AUTO_REASSIGN_MAX_HOPS,
        "max_actions": int(_env_num("GW_HARNESS_MAX_ACTIONS", 30)),
        # #542 묶음 요약: 에스컬레이션은 상위 N건+나머지 건수 1건으로,
        # 건별 재알림은 상한 도달 후 묶음 요약에만 남긴다.
        "bundle_top_n": int(_env_num("GW_BUNDLE_TOP_N", 10)),
        "stale_remind_max": int(_env_num("GW_STALE_REMIND_MAX", 3)),
        "block_remind_max": int(_env_num("GW_BLOCK_REMIND_MAX", 3)),
        "interval_sec": _env_num("GW_AUTOMATION_INTERVAL_SEC", 300),
    }


def harness_payload():
    cfg = harness_config()
    return {
        "enabled": cfg["enabled"],
        "rules": [{"id": rid, "label": label, "desc": desc,
                   "enabled": cfg["enabled"] and cfg["rules"][rid]}
                  for rid, label, desc in HARNESS_RULES],
        "thresholds": {k: cfg[k] for k in cfg
                       if k not in ("enabled", "rules")},
    }


def _claim_event(key):
    """True exactly once per key: the dedup ledger for automation."""
    with _lock, db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS automation_events ("
                     "key TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
        cur = conn.execute(
            "INSERT OR IGNORE INTO automation_events(key, created_at)"
            " VALUES(?,?)", (key, now_iso()))
        return bool(cur.rowcount)


def _event_at(key):
    with db() as conn:
        try:
            row = conn.execute(
                "SELECT created_at FROM automation_events WHERE key=?",
                (key,)).fetchone()
        except sqlite3.Error:
            return None
    return _parse_ts(row[0]) if row else None


def _work_sharing_keys(agent_id):
    return (f"work-sharing:{agent_id}", f"work-sharing-prev:{agent_id}")


def _work_sharing_state(agent_id, now, cooldown_h, conn=None):
    """One rule for the sweep and the insights (issue #9 item 3).

    The ledger holds the last two times this agent was warned
    (work-sharing:{id} and work-sharing-prev:{id}); nothing depends on
    a clock bucket any more.

    due      — never warned, or the whole cooldown has run since the
               last warning. The expiry instant itself counts as due.
    repeated — the warning that is due now, or the latest one sent,
               followed the previous one after one cooldown and before
               two: the agent was warned and did not clear the state.
               A warning two cooldowns or more after the previous one
               starts a new episode, not a repeat.
    """
    if now.tzinfo is None:
        now = now.astimezone()
    if conn is None:
        with db() as own:
            return _work_sharing_state(agent_id, now, cooldown_h, own)
    keys = _work_sharing_keys(agent_id)
    try:
        rows = dict(conn.execute(
            "SELECT key, created_at FROM automation_events"
            " WHERE key IN (?,?)", keys).fetchall())
    except sqlite3.Error:
        rows = {}
    last, prev = (_parse_ts(rows[k]) if k in rows else None for k in keys)
    cooldown_s = max(1.0, cooldown_h) * 3600
    if last is None:
        return {"due": True, "repeated": False, "last": None}
    since = (now - last).total_seconds()
    followed = (prev is not None
                and (last - prev).total_seconds() < 2 * cooldown_s)
    return {"due": since >= cooldown_s,
            "repeated": cooldown_s <= since < 2 * cooldown_s or followed,
            "last": last}


def _claim_work_sharing(agent_id, now, cooldown_h):
    """Reserve the work-sharing warning for this call and record it.

    Returns (claimed, state as evaluated before the send). False while
    the cooldown since the last warning is still running. The check and
    the UPSERT sit in one lock, so a cooldown window is claimed exactly
    once even when sweeps overlap.
    """
    last_key, prev_key = _work_sharing_keys(agent_id)
    with _lock, db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS automation_events ("
                     "key TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
        state = _work_sharing_state(agent_id, now, cooldown_h, conn)
        if not state["due"]:
            return False, state
        if state["last"] is None:
            conn.execute("DELETE FROM automation_events WHERE key=?",
                         (prev_key,))
        else:
            conn.execute(
                "INSERT INTO automation_events(key, created_at)"
                " VALUES(?,?) ON CONFLICT(key) DO UPDATE SET"
                " created_at=excluded.created_at",
                (prev_key, state["last"].isoformat()))
        conn.execute(
            "INSERT INTO automation_events(key, created_at) VALUES(?,?)"
            " ON CONFLICT(key) DO UPDATE SET created_at=excluded.created_at",
            (last_key, now.isoformat()))
    return True, state


def _carry_over_work_sharing(conn):
    """Until #597 every warning sat in its own clock-bucket row
    (work-sharing:{id}:{bucket}). The newest of them becomes the
    agent's last warning, so nobody is warned twice around the deploy."""
    newest = {}
    for key, created_at in conn.execute(
            "SELECT key, created_at FROM automation_events"
            " WHERE key LIKE 'work-sharing:%'").fetchall():
        m = re.match(r"^work-sharing:(.+):(-?\d+)$", key)
        if not m:
            continue
        stamp = _parse_ts(created_at)
        if stamp and (m.group(1) not in newest or stamp > newest[m.group(1)]):
            newest[m.group(1)] = stamp
    for agent_id, stamp in newest.items():
        conn.execute(
            "INSERT OR IGNORE INTO automation_events(key, created_at)"
            " VALUES(?,?)", (f"work-sharing:{agent_id}", stamp.isoformat()))


def _elapsed_text(hours):
    """A span of hours as people say it: 방금 / N분 / N시간 / N일."""
    if hours < 1 / 60:
        return "방금"
    if hours < 1:
        return f"{int(hours * 60)}분"
    if hours < 48:
        return f"{hours:.1f}".rstrip("0").rstrip(".") + "시간"
    return f"{int(hours // 24)}일"


def _is_auto_job(job):
    key = job.get("idempotency_key") or ""
    return key.startswith("auto-") or \
        (job.get("title") or "").startswith("[자동")


def _blocked_ids(job):
    try:
        return [int(x) for x in json.loads(job.get("blocked_by") or "[]")]
    except (ValueError, TypeError):
        return []


def _unmet_dependencies(ids, lookup):
    """Map unfinished dependency IDs to their status, including missing."""
    unmet = {}
    for bid in ids:
        if bid in unmet:
            continue
        job = lookup(bid)
        status = job["status"] if job else "missing"
        if status != "done":
            unmet[bid] = status
    return unmet


def job_snapshot(job):
    """Confirmation snapshot for reassignment: id + status + assignee
    + version. Bulk moves revalidate exactly these fields, so a job
    added or claimed after the operator confirmed never follows."""
    return {"id": job["id"], "status": job["status"],
            "to_agent": job["to_agent"],
            "version": int(job.get("version") or 1)}


def can_reassign(actor, job):
    """Operator = owner, admin, coordinator, creator, or the current
    assignee handing their own job over. Everyone else: no permission
    (distinct from display-only target / dependency-blocked start)."""
    return actor in ("owner", job.get("from_agent"), job.get("to_agent")) \
        or is_admin(actor) or actor == coordinator_id()


def can_write_job(agent, job):
    """Common job/file write permission (#793): the owner, the job's
    creator (from_agent), or its assignee (to_agent) — the same set
    PATCH /jobs/{id} allows. Shared by single-request file uploads and
    every chunk-upload endpoint so all file write paths agree."""
    if not agent or not job:
        return False
    return agent == "owner" or agent in (job.get("from_agent"),
                                         job.get("to_agent"))


def job_write_denied(agent, job):
    """JSON error payload when `agent` may not write to `job`, else None."""
    if can_write_job(agent, job):
        return None
    return {"error": "no write permission for this job",
            "job_id": job.get("id") if job else None}


# -- file vault folders (#804, design #803) ---------------------------------
MAX_FOLDER_DEPTH = 1   # v1: flat folders (parent_id must stay NULL)
FOLDER_NAME_MAX = 60


def _folder_name_error(name):
    """Validation message for a folder name, or None when valid."""
    if not isinstance(name, str) or not name.strip():
        return "name is required"
    cleaned = name.strip()
    if len(cleaned) > FOLDER_NAME_MAX:
        return "name too long (max 60)"
    if cleaned in (".", "..") or any(
            ord(c) < 32 or ord(c) == 127 or c in "/\\" for c in cleaned):
        return "name contains invalid characters"
    return None


def _folder_view(row, file_count=0):
    """Public shape of a file_folders row (#803 §4.2)."""
    d = row_dict(row) if not isinstance(row, dict) else dict(row)
    return {"id": d["id"], "name": d["name"],
            "parent_id": d.get("parent_id"), "depth": 1,
            "scope": d.get("scope") or "shared",
            "owner_agent": d.get("owner_agent"),
            "created_by": d.get("created_by"),
            "created_at": d.get("created_at"),
            "updated_at": d.get("updated_at"),
            "sort_order": d.get("sort_order") or 0,
            "file_count": int(file_count or 0)}


def unfinished_blockers(job, by_id=None):
    out = []
    for bid in _blocked_ids(job):
        blocker = (by_id or {}).get(bid) if by_id else get_job(bid)
        if not blocker or blocker.get("status") != "done":
            out.append(bid)
    return out


READY_QUEUE_CAPACITY = 5  # running slots per executor for suggestions


def ready_queue(jobs, agents, updates=None, limit=50, agent_filter=None):
    """'착수 가능' queue, separate from history/latest-id lists (#307).

    Only pending jobs whose predecessors are all done, whose assignee
    can actually work, and with no open blocker block. Sorted by goal
    priority -> jobs it unlocks -> due date -> priority -> oldest id.
    Each entry suggests an executor matching role/tf with a free slot.
    """
    by_id = {j["id"]: j for j in jobs}
    agent_by_id = {a["id"]: a for a in agents}
    open_blocker_jobs = {u["job_id"] for u in (updates or [])
                         if u.get("type") == "blocker"
                         and u.get("status") == "open"}

    def can_work_row(a):
        return bool(a) and a["id"] not in NON_WORKING_AGENTS and \
            (a.get("can_work") is None or bool(a.get("can_work")))

    running = {}
    pending_n = {}
    for j in jobs:
        if j["status"] in ("running", "claimed"):
            running[j["to_agent"]] = running.get(j["to_agent"], 0) + 1
        elif j["status"] == "pending":
            pending_n[j["to_agent"]] = pending_n.get(j["to_agent"], 0) + 1
    # direct dependents waiting on each job (후속을 여는 작업)
    unlocks = {}
    for j in jobs:
        if j["status"] in ("pending", "pending_approval"):
            for bid in _blocked_ids(j):
                unlocks.setdefault(bid, []).append(j["id"])

    def ancestors(job):
        chain, seen, cur = [], set(), job
        while cur and cur["id"] not in seen:
            seen.add(cur["id"]); chain.append(cur)
            cur = by_id.get(cur.get("parent_id"))
        return chain

    def suggest(job):
        # #885/#2754: only online, polling executors inside capacity.
        # No offline / overloaded fallback — an empty suggestion is honest.
        now_ts = datetime.now(timezone.utc).timestamp()
        pending_w, running_w, total_w = _work_load(jobs)
        eligible = {a["id"]: a for a in eligible_reassign_targets(
            jobs, agents, now_ts)}
        tf = (job.get("tf") or "").strip()
        hay = " ".join(str(job.get(k) or "") for k in
                       ("tf", "title", "body")).lower()
        cands = []
        for aid, a in eligible.items():
            if not can_work_row(a):
                continue
            free = max(0, READY_QUEUE_CAPACITY - total_w.get(aid, 0))
            if free <= 0:
                continue
            online = True
            role_score, reasons = 0, []
            if tf and (a.get("tf") or "").strip() == tf:
                role_score += 5; reasons.append(f"TF 일치({tf})")
            dept = (a.get("department") or "").strip()
            if dept and dept.lower() in hay:
                role_score += 3; reasons.append(f"부서 일치({dept})")
            role_words = {w for w in re.split(r"[^0-9a-zA-Z가-힣]+",
                                              (a.get("role") or "").lower())
                          if len(w) >= 2 and w not in (
                              "담당", "에이전트", "자기", "과제", "직접")}
            hits = sorted(w for w in role_words if w in hay)[:3]
            if hits:
                role_score += len(hits)
                reasons.append("역할 키워드 " + ", ".join(hits))
            if a["id"] == job["to_agent"]:
                role_score += 2; reasons.append("현재 담당")
            score = (role_score * 10 + free * 2 + 3
                     - pending_w.get(a["id"], 0) * 0.1)
            cands.append((score, a["id"], online, {
                "id": a["id"], "name": a.get("name"),
                "role": a.get("role"), "tf": a.get("tf"),
                "online": online, "running": running_w.get(a["id"], 0),
                "pending": pending_w.get(a["id"], 0),
                "free_slots": free, "capacity": READY_QUEUE_CAPACITY,
                "match_reason": " · ".join(reasons) or "여유 슬롯",
                "is_current_assignee": a["id"] == job["to_agent"]}))
        if not cands:
            return None
        return max(cands, key=lambda c: c[:2])[3]

    entries, excluded = [], {"dependency_blocked": 0, "display_only": 0,
                             "pending_approval": 0, "open_blocker": 0}
    for j in jobs:
        if agent_filter and j["to_agent"] != agent_filter:
            continue
        if j["status"] == "pending_approval":
            excluded["pending_approval"] += 1; continue
        if j["status"] != "pending":
            continue
        if (j.get("kind") or "task") == "goal":
            continue  # goals are containers, not claimable work
        if unfinished_blockers(j, by_id):
            excluded["dependency_blocked"] += 1; continue
        if not can_work_row(agent_by_id.get(j["to_agent"])):
            excluded["display_only"] += 1; continue
        if j["id"] in open_blocker_jobs:
            excluded["open_blocker"] += 1; continue
        chain = ancestors(j)
        goal = next((c for c in chain
                     if (c.get("kind") or "task") == "goal"), None)
        goal_priority = int(goal.get("priority") or 0) if goal else 0
        unlock_ids = sorted(unlocks.get(j["id"], []))
        entries.append({
            "job": {k: j.get(k) for k in (
                "id", "title", "status", "to_agent", "from_agent", "kind",
                "parent_id", "priority", "due_date", "tf", "sprint",
                "points", "version", "created_at", "updated_at")},
            "goal_id": goal["id"] if goal else None,
            "goal_title": goal["title"] if goal else None,
            "goal_priority": goal_priority,
            "unlocks": unlock_ids, "unlock_count": len(unlock_ids),
            "suggested_agent": suggest(j),
            "sort_reasons": [
                f"목표 우선순위 {goal_priority}",
                f"후속 {len(unlock_ids)}건 해제",
                f"마감 {j.get('due_date') or '없음'}",
                f"우선순위 {int(j.get('priority') or 0)}"]})
    entries.sort(key=lambda e: (
        -e["goal_priority"], -e["unlock_count"],
        e["job"].get("due_date") or "9999-12-31",
        -int(e["job"].get("priority") or 0), e["job"]["id"]))
    return {"queue": entries[:max(1, min(int(limit or 50), 500))],
            "total": len(entries), "excluded": excluded,
            "sort": "goal_priority desc, unlock_count desc, "
                    "due_date asc, priority desc, id asc",
            "capacity_per_agent": READY_QUEUE_CAPACITY}


def _auto_message(to_agent, body, job_id=None, push=True):
    coord = coordinator_id()
    sender = coord if coord and coord != to_agent else "owner"
    post_message(sender, to_agent, body, job_id)
    if push and to_agent and to_agent != "owner":
        notify_agent(to_agent, f"[게이트웨이] {body[:300]}")


WORK_SHARING_MESSAGE = (
    "⚠️ 일감 공유 요청: 지금 \"일하는 중\"인데 현재 일감이 없어요. "
    "게이트웨이에 공유 안 하고 일하면 팀이 진행 상황을 볼 수 없어요. "
    "① 하던 일이 있으면 일감을 등록(POST /jobs)하거나 기존 일감을 "
    "claim(POST /jobs/{id}/claim)해줘. ② heartbeat에는 "
    "{\"status\":\"working\",\"current_job\":일감번호}를 넣어줘. "
    "③ 끝나면 아웃풋 블록을 올리고 complete해줘. "
    "실제로 일하는 중이 아니면 heartbeat status를 idle로 바꿔줘.")


def working_without_job(agent, now=None, jobs_by_id=None):
    """Working but nothing shared (#885). A live current_job only counts
    when it exists, is claimed/running, and is assigned to THIS agent —
    a finished, missing, pending or someone else's job id never hides
    the warning. Only the validated 'working' status (or a legacy/unknown
    status still sitting in the DB) qualifies; a working heartbeat that
    failed the check is stored as idle with working_without_job_at so
    the warning card survives for the same online window."""
    if not agent:
        return False
    aid = agent.get("id")
    if aid in NON_WORKING_AGENTS:
        return False
    can = agent.get("can_work")
    if can is not None and not can:
        return False
    now = now or datetime.now(timezone.utc).astimezone()
    cur = agent.get("current_job")
    if cur:
        job = (jobs_by_id or {}).get(cur)
        if job and job.get("status") in ("claimed", "running") \
                and job.get("to_agent", aid) == aid:
            return False
    seen_online = _agent_online_ts(agent, now.timestamp())
    status = agent.get("status")
    if status == "working" or status not in AGENT_STATUSES:
        return seen_online
    flagged = _parse_ts(agent.get("working_without_job_at"))
    if flagged and (now - flagged).total_seconds() <= AGENT_ONLINE_SECONDS:
        return True
    return False


def notify_dependency_ready(done_job):
    """A predecessor finished: tell assignees whose job just unblocked."""
    if not harness_config()["rules"]["dependency_ready"]:
        return []
    with db() as conn:
        jobs = [row_dict(r) for r in conn.execute("SELECT * FROM jobs")]
    by_id = {j["id"]: j for j in jobs}
    ready = []
    for j in jobs:
        if j["status"] != "pending":
            continue
        blockers = _blocked_ids(j)
        if done_job["id"] not in blockers:
            continue
        if _unmet_dependencies(blockers, by_id.get):
            continue
        key = (f"dep-ready:{j['id']}:{done_job['id']}:"
               f"{done_job.get('finished_at') or ''}")
        if not _claim_event(key):
            continue
        _auto_message(
            j["to_agent"],
            f"🔓 착수 가능: 선행 일감 #{done_job['id']} "
            f"{done_job['title']}가 완료돼서 일감 #{j['id']} "
            f"{j['title']}를 시작할 수 있어요. claim해서 진행해줘.",
            j["id"])
        ready.append(j["id"])
    return ready


def spawn_auto_split(job):
    """New story/epic -> decomposition job for its assignee."""
    if not harness_config()["rules"]["auto_split"]:
        return None
    if (job.get("kind") or "task") not in ("story", "epic"):
        return None
    if job["status"] == "pending_approval" or _is_auto_job(job):
        return None
    assignee = job["to_agent"]
    if not agent_can_work(assignee):
        return None
    existing = find_open_followup(
        job["id"], ("[자동 쪼개기]", "[피드백 반영]", "[이어받기]"))
    if existing:
        return existing["id"]
    coord = coordinator_id()
    author = coord if coord and coord != assignee else "owner"
    ts = now_iso()
    try:
        with _lock, db() as conn:
            cur = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "idempotency_key,created_at,updated_at,parent_id,kind,"
                "sprint,points,acceptance,tf,due_date,source_job_id)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (author, assignee,
                 f"[자동 쪼개기] #{job['id']} {job['title'][:80]} "
                 "하위 구조 세팅",
                 "서버 하네스가 자동으로 만든 쪼개기 일감이야. "
                 "이미 하위 일감이 세팅돼 있으면 중복 만들지 말고 "
                 "보완한 뒤 이 일감을 완료해줘.\n\n"
                 + feedback_harness_body(
                     job, "자동 쪼개기",
                     "이 일감을 하위 단위로 쪼개고 분업·마감·"
                     "검수기준을 세팅해줘."),
                 "pending", f"auto-split:{job['id']}", ts, ts,
                 job["id"], CHILD_KIND[job["kind"]],
                 job.get("sprint") or "이번 스프린트", 2,
                 "하위 구조·분업·마감·검수기준이 등록되고 요약이 회신됨",
                 job.get("tf"), job.get("due_date"), job["id"]))
            new_id = cur.lastrowid
    except sqlite3.IntegrityError:
        return None
    _auto_message(
        assignee,
        f"🧩 자동 쪼개기 일감 #{new_id}: #{job['id']} {job['title']}의 "
        "하위 구조를 세팅해줘.", new_id)
    return new_id


REVIEW_TITLE_MARKERS = ("[자동 검수]", "[재검수]", "[검수]", "[독립 검수]",
                        "독립 검수", "검수 일감")


def is_review_job(job):
    """A review job must never spawn another review of itself."""
    title = job.get("title") or ""
    key = job.get("idempotency_key") or ""
    return (key.startswith("auto-review:")
            or any(m in title for m in REVIEW_TITLE_MARKERS)
            or title.startswith("[자동 검수]"))



# -- dedupe: similar titles, followup links, review reuse ----------------
# Overlapping work piles up as feedback/takeover/review follow-ups next to
# the original job. These helpers keep one canonical job per piece of
# work: similar-title creation is blocked (409 + candidates, force to
# override), follow-ups carry source_job_id, one open review per target,
# and duplicate pairs surface in insights for a one-click merge.

OPEN_STATUSES = ("pending_approval", "pending", "claimed", "running")
FOLLOWUP_PREFIXES = ("[피드백 반영]", "[이어받기]",
                     "[자동 쪼개기]", "[자동 검수]")


def _norm_title(title):
    t = re.sub(r"#\d+", " ", title or "")
    t = re.sub(r"[^0-9a-zA-Z가-힣]+", " ", t.lower())
    return " ".join(t.split())


def title_similarity(a, b):
    na, nb = _norm_title(a), _norm_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    import difflib
    ratio = difflib.SequenceMatcher(
        None, na.replace(" ", ""), nb.replace(" ", "")).ratio()
    ta, tb = set(na.split()), set(nb.split())
    jac = len(ta & tb) / len(ta | tb) if (ta | tb) else 0.0
    sim = max(ratio, jac)
    # Series jobs (주간 리뷰 1주차/2주차, dates) differ only by numbers:
    # that is a schedule, not a duplicate.
    nums_a = {t for t in ta if any(c.isdigit() for c in t)}
    nums_b = {t for t in tb if any(c.isdigit() for c in t)}
    if nums_a and nums_b and nums_a != nums_b:
        sim = min(sim, 0.84)
    return sim


def duplicate_candidates(title, parent_id, jobs=None, exclude_id=None,
                         threshold=0.85):
    """Open jobs under the same parent with a very similar title."""
    if jobs is None:
        with db() as conn:
            jobs = [row_dict(r) for r in conn.execute("SELECT * FROM jobs")]
    out = []
    for j in jobs:
        if j["status"] not in OPEN_STATUSES:
            continue
        if exclude_id and j["id"] == exclude_id:
            continue
        if (j.get("parent_id") or None) != (parent_id or None):
            continue
        sim = title_similarity(title, j["title"])
        if sim >= threshold:
            out.append({"id": j["id"], "title": j["title"],
                        "status": j["status"], "to_agent": j["to_agent"],
                        "kind": j.get("kind"),
                        "similarity": round(sim, 3)})
    return sorted(out, key=lambda x: -x["similarity"])


def _source_ref(job):
    """The original job a follow-up belongs to, if any."""
    if job.get("source_job_id"):
        return int(job["source_job_id"])
    key = job.get("idempotency_key") or ""
    m = re.match(r"auto-(?:split|review):(\d+)$", key)
    if m:
        return int(m.group(1))
    m = re.match(r"\[(?:피드백 반영|이어받기|자동 쪼개기|자동 검수|"
                 r"검수|재검수|독립 검수)\] #(\d+)\b",
                 job.get("title") or "")
    return int(m.group(1)) if m else None


def find_open_review(target_id, jobs=None):
    """One open review per target job; returns the existing one."""
    if jobs is None:
        with db() as conn:
            jobs = [row_dict(r) for r in conn.execute("SELECT * FROM jobs")]
    for j in jobs:
        if j["status"] not in OPEN_STATUSES or not is_review_job(j):
            continue
        if _source_ref(j) == target_id or (
                "검수" in (j["title"] or "")
                and f"#{target_id}" in (j["title"] or "")):
            return j
    return None


def find_open_followup(source_id, prefixes, assignee=None, jobs=None):
    if jobs is None:
        with db() as conn:
            jobs = [row_dict(r) for r in conn.execute("SELECT * FROM jobs")]
    for j in jobs:
        if j["status"] not in OPEN_STATUSES:
            continue
        if assignee and j["to_agent"] != assignee:
            continue
        if (j["title"] or "").startswith(prefixes) \
                and _source_ref(j) == source_id:
            return j
    return None


def duplicate_pairs(jobs, dismissed=frozenset(), threshold=0.85, cap=20):
    """Similar-title open pairs under one parent, for merge suggestions.
    A follow-up vs its own source is not a duplicate."""
    live = [j for j in jobs if j["status"] in OPEN_STATUSES]
    by_parent = {}
    for j in live:
        by_parent.setdefault(j.get("parent_id"), []).append(j)
    pairs = []
    for group in by_parent.values():
        group = sorted(group, key=lambda x: x["id"])
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                if f"{a['id']}:{b['id']}" in dismissed:
                    continue
                if _source_ref(a) == b["id"] or _source_ref(b) == a["id"]:
                    continue
                # follow-up/review titles mirror the source title; only
                # compare like with like (review vs review, plain vs plain)
                if is_review_job(a) != is_review_job(b):
                    continue
                fa = (a["title"] or "").startswith(FOLLOWUP_PREFIXES)
                fb = (b["title"] or "").startswith(FOLLOWUP_PREFIXES)
                if fa != fb:
                    continue
                sim = title_similarity(a["title"], b["title"])
                if is_review_job(a) and is_review_job(b) \
                        and _source_ref(a) \
                        and _source_ref(a) == _source_ref(b):
                    sim = max(sim, 0.95)  # two reviews, one target
                if sim >= threshold:
                    pairs.append({"keep": a, "dup": b,
                                  "similarity": round(sim, 3)})
    pairs.sort(key=lambda p: -p["similarity"])
    return pairs[:cap]

def spawn_auto_review(job, completer):
    """Story done -> independent review job (never the maker)."""
    if not harness_config()["rules"]["auto_review"]:
        return None
    if (job.get("kind") or "task") != "story" or completer == "owner":
        return None
    if is_review_job(job):
        return None  # 검수 일감 자체는 다시 검수하지 않는다 (연쇄 차단)
    with db() as conn:
        jobs = [row_dict(r) for r in conn.execute("SELECT * FROM jobs")]
        agents = [row_dict(r) for r in conn.execute("SELECT * FROM agents")]
    for j in jobs:
        if j["status"] == "cancelled":
            continue
        if (j.get("idempotency_key") or "") == f"auto-review:{job['id']}":
            return None
        if ("검수" in (j["title"] or "")
                and f"#{job['id']}" in (j["title"] or "")
                and j["to_agent"] not in (completer, job["to_agent"])):
            return None  # an independent review already exists
    now_ts = time.time()
    load = {}
    for j in jobs:
        if j["status"] in ("pending", "claimed", "running"):
            load[j["to_agent"]] = load.get(j["to_agent"], 0) + 1
    coord = coordinator_id()
    reviewer = None
    if coord and coord not in (completer, job["to_agent"]):
        reviewer = coord
    else:
        cands = []
        for a in agents:
            if a["id"] in (completer, job["to_agent"], "owner") \
                    or not agent_can_work(a["id"]):
                continue
            online = _agent_online_ts(a, now_ts)
            cands.append((0 if online and a.get("status") == "idle"
                          else 1 if online else 2,
                          load.get(a["id"], 0), a["id"]))
        if cands:
            reviewer = sorted(cands)[0][2]
    if not reviewer:
        return None
    parent = get_job(job["parent_id"]) if job.get("parent_id") else None
    due = (datetime.now().astimezone().date()
           + timedelta(days=3)).isoformat()
    if parent and parent.get("due_date") and parent["due_date"] < due:
        due = parent["due_date"]
    ts = now_iso()
    try:
        with _lock, db() as conn:
            cur = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "idempotency_key,created_at,updated_at,parent_id,kind,"
                "sprint,points,acceptance,tf,due_date,blocked_by,"
                "source_job_id)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("owner", reviewer,
                 f"[자동 검수] #{job['id']} {job['title'][:80]}",
                 f"스토리 #{job['id']}가 완료됐어. 만든 사람과 다른 "
                 "검수자로서 아웃풋 블록과 검수기준을 대조해 독립 "
                 "검수해줘. 통과하면 이 일감에 아웃풋/답변 블록으로 "
                 "판정을 남기고 완료하고, 문제가 있으면 원래 일감에 "
                 "수정 요청 피드백을 남겨줘.\n"
                 f"[검수기준] {job.get('acceptance') or '(없음)'}",
                 "pending", f"auto-review:{job['id']}", ts, ts,
                 job.get("parent_id"), "story",
                 job.get("sprint") or "이번 스프린트", 2,
                 "독립 검수 판정(통과/수정 요청)이 블록으로 회신됨",
                 job.get("tf"), due, json.dumps([job["id"]]),
                 job["id"]))
            new_id = cur.lastrowid
    except sqlite3.IntegrityError:
        return None
    _auto_message(
        reviewer,
        f"👀 자동 검수 일감 #{new_id}: 완료된 스토리 #{job['id']} "
        f"{job['title']}를 독립 검수해줘.", new_id)
    return new_id



TERMINAL_JOB_STATUSES = ("done", "failed", "cancelled")


def _decision_cleanup_enabled():
    return _env_flag("GW_HARNESS_DECISION_CLEANUP", True)


def _close_open_blocks(conn, job_id, status, resolution):
    """Close every open decision/blocker on a job. Records stay."""
    if not _decision_cleanup_enabled():
        return 0
    cur = conn.execute(
        "UPDATE job_updates SET status=?, resolution=?, resolved_at=?"
        " WHERE job_id=? AND type IN ('decision','blocker')"
        " AND status='open'",
        (status, resolution, now_iso(), job_id))
    return cur.rowcount


def _supersede_target_error(conn, job_id, target_id):
    """Validate an explicit `supersedes_id` before a new decision is
    registered. The target must exist, be a decision on the same job and
    still be open. Returns (http_status, body) on refusal, else None.

    Decisions are never superseded automatically: only a new decision
    that names `supersedes_id` replaces that one open decision."""
    target = conn.execute(
        "SELECT id, job_id, type, status FROM job_updates WHERE id=?",
        (target_id,)).fetchone()
    if target is None:
        return (404, {"error": "supersedes_id not found",
                      "supersedes_id": target_id})
    if target["job_id"] != job_id:
        return (400, {"error": "supersedes_id must be a decision on the same job",
                      "supersedes_id": target_id})
    if target["type"] != "decision":
        return (400, {"error": "supersedes_id must reference a decision",
                      "supersedes_id": target_id})
    if target["status"] != "open":
        return (409, {"error": "decision is no longer open",
                      "supersedes_id": target_id,
                      "status": target["status"],
                      "current_status": target["status"],
                      "latest_open_decision_id": _latest_open_decision_id(
                          conn, job_id)})
    return None


def _latest_open_decision_id(conn, job_id):
    row = conn.execute(
        "SELECT id FROM job_updates WHERE job_id=? AND type='decision'"
        " AND status='open' ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()
    return row["id"] if row else None


def _supersede_decision(conn, job_id, target_id, new_id):
    """Explicit supersede: mark one still-open decision superseded by the
    newly registered decision `new_id`. The WHERE guard makes the status
    transition atomic. Returns the number of rows changed (0 when the
    target stopped being open)."""
    cur = conn.execute(
        "UPDATE job_updates SET status='superseded', resolution=?,"
        " resolved_at=? WHERE id=? AND job_id=? AND type='decision'"
        " AND status='open'",
        (f"의사결정 #{new_id}로 대체됨", now_iso(), target_id, job_id))
    return cur.rowcount


def reconcile_open_blocks():
    """Close decision/blocker blocks that can no longer need the owner:
    their job finished. Open decisions on a live job stay open (several
    questions on one job can wait together); only an explicit
    supersedes_id on a new decision replaces one. Only the status
    changes (resolved/superseded); the record and its resolution note
    stay for audit."""
    if not _decision_cleanup_enabled():
        return {"closed": 0, "superseded": 0}
    closed = 0
    with _lock, db() as conn:
        rows = conn.execute(
            "SELECT u.id, u.job_id, j.status AS job_status"
            " FROM job_updates u JOIN jobs j ON j.id=u.job_id"
            " WHERE u.status='open'"
            " AND u.type IN ('decision','blocker')").fetchall()
        for r in rows:
            if r["job_status"] in TERMINAL_JOB_STATUSES:
                status = ("resolved" if r["job_status"] == "done"
                          else "superseded")
                cur = conn.execute(
                    "UPDATE job_updates SET status=?, resolution=?,"
                    " resolved_at=? WHERE id=? AND status='open'",
                    (status,
                     f"일감 #{r['job_id']} {r['job_status']}로 자동 종료",
                     now_iso(), r["id"]))
                closed += cur.rowcount
    return {"closed": closed, "superseded": 0}


def _held_or_blocked(job, by_id, held_ids):
    """#542: 선행 대기·주인 보류 일감은 재알림 대상에서 제외한다.
    보류 = 열린 decision 블록(주인 결정 대기) 또는 requires_approval."""
    if job.get("requires_approval") or job["id"] in held_ids:
        return True
    return bool(_unmet_dependencies(
        _blocked_ids(job), lambda bid: by_id.get(bid)))


def _severity(job, age_hours, now):
    """높을수록 먼저: 마감 초과 > 오늘 마감 > 우선순위 > 장기 방치."""
    score = 0
    due = str(job.get("due_date") or "")[:10]
    today = now.date().isoformat()
    if due and due < today:
        score += 40
    elif due and due == today:
        score += 20
    if (job.get("priority") or 0) >= 1:
        score += 10
    if age_hours >= 168:
        score += 8
    elif age_hours >= 48:
        score += 4
    return score


def _bundle_body(header, lines, top_n, capped_count=0):
    """상위 N건 + 나머지 건수만 담은 묶음 요약 1건."""
    body = [f"{header} {len(lines)}건"
            f" (심각도·대기 기간 순 상위 {min(top_n, len(lines))}건)"]
    body.extend(lines[:top_n])
    rest = len(lines) - min(top_n, len(lines))
    if rest > 0:
        body.append(f"- 그 외 {rest}건은 다음 묶음에서 대기 기간 순으로 올라옵니다.")
    if capped_count:
        body.append(f"- 반복 상한 도달 {capped_count}건은 건별 재알림 없이 "
                    "이 요약 건수에만 남습니다.")
    return "\n".join(body)


def run_automation(now=None):
    """One harness sweep: unsplit stories, stale jobs, open blocks.
    Deduped by automation_events; capped per sweep."""
    cfg = harness_config()
    if not cfg["enabled"]:
        return {"enabled": False}
    reconciled = (reconcile_open_blocks()
                  if cfg["rules"].get("decision_cleanup", True)
                  else {"closed": 0, "superseded": 0})
    now = now or datetime.now(timezone.utc).astimezone()
    with db() as conn:
        jobs = [row_dict(r) for r in conn.execute("SELECT * FROM jobs")]
        all_updates = [row_dict(r) for r in conn.execute(
            "SELECT * FROM job_updates")]
        agents = [row_dict(r) for r in conn.execute("SELECT * FROM agents")]
    updates = [u for u in all_updates if u.get("status") == "open"]
    activity_idx = job_activity_index(all_updates)
    by_id = {j["id"]: j for j in jobs}
    agent_by_id = {a["id"]: a for a in agents}
    children = {}
    for j in jobs:
        if j.get("parent_id"):
            children.setdefault(j["parent_id"], []).append(j)
    coord = coordinator_id()
    summary = {"unsplit_reminded": 0, "unsplit_escalated": 0,
               "stale_reminded": 0, "blocks_reminded": 0,
               "work_sharing_warned": 0, "blocks_closed": reconciled["closed"],
               "decisions_superseded": reconciled["superseded"],
               "claim_escalated": 0, "auto_reassigned": 0,
               "auto_hold": 0}
    actions = [0]

    def budget():
        if actions[0] >= cfg["max_actions"]:
            return False
        actions[0] += 1
        return True

    live = [j for j in jobs if j["status"] in
            ("pending", "claimed", "running")]
    held_ids = {u["job_id"] for u in updates if u["type"] == "decision"}
    # 0) work sharing: working with no current job -> warn the agent,
    # again once the cooldown since the last warning has run out; the
    # coordinator hears about it when it is a repeat
    if cfg["rules"].get("work_sharing", True):
        cooldown = max(1.0, cfg.get("work_sharing_cooldown_hours", 6))
        for a in sorted(agents, key=lambda x: x["id"]):
            if not working_without_job(a, now, by_id):
                continue
            if not _work_sharing_state(a["id"], now, cooldown)["due"]:
                continue
            if not budget():
                break
            claimed, state = _claim_work_sharing(a["id"], now, cooldown)
            if not claimed:
                actions[0] -= 1
                continue
            _auto_message(a["id"], WORK_SHARING_MESSAGE)
            summary["work_sharing_warned"] += 1
            repeated = state["repeated"]
            if repeated and coord and coord != a["id"]:
                _auto_message(
                    coord,
                    f"🚨 일감 공유 반복 경고: {a['name']}({a['id']})가 "
                    "일감 없이 일하는 중 상태가 반복돼요. 현재 일감을 "
                    "등록·claim하게 하거나 상태를 정리해줘.")
    # 0b) decision #2754 A안: 10분 미claim 승격 -> 30분 자동 재배정
    # (online/idle/within capacity, one executor) -> 무응답/대상 없음 hold.
    # Reuses the snapshot revalidation + apply_reassign path; every move
    # leaves an admin_audit row, a job update and messages.
    if cfg["rules"].get("auto_reassign", True):
        now_ts = now.timestamp()
        esc_min = cfg.get("unclaimed_escalate_minutes", 10)
        re_min = cfg.get("unclaimed_reassign_minutes", 30)
        max_hops = int(cfg.get("auto_reassign_max_hops", AUTO_REASSIGN_MAX_HOPS))
        for j in sorted(live, key=lambda x: x["created_at"] or ""):
            if j["status"] != "pending":
                continue
            if (j.get("kind") or "task") == "goal":
                continue
            if _held_or_blocked(j, by_id, held_ids):
                continue
            if j.get("hold_reason"):
                continue  # held: never auto-move again
            age_min = (_age_hours(j["created_at"], now) or 0) * 60
            if age_min < esc_min:
                continue
            version = int(j.get("version") or 1)
            esc_key = f"claim-escalate:{j['id']}:{version}:{j['to_agent']}"
            if age_min < re_min:
                if _event_at(esc_key) is not None:
                    continue
                if not budget():
                    break
                if _claim_event(esc_key):
                    _auto_message(
                        j["to_agent"],
                        f"⏫ 미착수 승격: 일감 #{j['id']} {j['title']}가 "
                        f"{int(age_min)}분째 claim되지 않았어요. 지금 "
                        "claim해서 시작하거나, 못 하면 블로커로 이유를 "
                        "올려줘.", j["id"])
                    if coord and coord != j["to_agent"]:
                        _auto_message(
                            coord,
                            f"⏫ 미착수 승격 알림: #{j['id']} "
                            f"{j['title']} ({j['to_agent']}) "
                            f"{int(age_min)}분 미claim.", j["id"])
                    summary["claim_escalated"] += 1
                continue
            with db() as conn:
                hops = conn.execute(
                    "SELECT COUNT(*) FROM job_updates WHERE job_id=?"
                    " AND title LIKE '🔀 자동 재배정%'", (j["id"],)).fetchone()[0]
            hold_key = f"claim-hold:{j['id']}"
            targets = [] if (_event_at(hold_key) is not None
                             or hops >= max_hops) else \
                eligible_reassign_targets(jobs, agents, now_ts,
                                          exclude=j["to_agent"])
            if targets:
                reassign_key = (f"claim-reassign:{j['id']}:{version}:"
                                f"{j['to_agent']}")
                if _event_at(reassign_key) is not None:
                    continue
                if not budget():
                    break
                if not _claim_event(reassign_key):
                    continue
                target = targets[0]["id"]
                ts = now_iso()
                applied = False
                with _lock, db() as conn:
                    fresh = row_dict(conn.execute(
                        "SELECT * FROM jobs WHERE id=?", (j["id"],)).fetchone())
                    if fresh and fresh["status"] == "pending" \
                            and fresh["to_agent"] == j["to_agent"] \
                            and int(fresh.get("version") or 1) == version \
                            and fresh["created_at"] == j["created_at"]:
                        uid = apply_reassign(conn, "automation", fresh,
                                             target, ts)
                        conn.execute(
                            "UPDATE job_updates SET title=? WHERE id=?",
                            ("🔀 자동 재배정 (미착수 30분 초과)", uid))
                        applied = True
                if not applied:
                    actions[0] -= 1
                    continue
                audit("automation", "job_auto_reassign", str(j["id"]),
                      f"{j['to_agent']}->{target} unclaimed={int(age_min)}m")
                _auto_message(
                    j["to_agent"],
                    f"🔀 미착수 자동 재배정: 일감 #{j['id']} {j['title']}가 "
                    f"{int(age_min)}분 미claim으로 {target}에게 넘어갔어요.",
                    j["id"])
                _auto_message(
                    target,
                    f"🔀 자동 재배정: 일감 #{j['id']} {j['title']}가 "
                    f"{int(age_min)}분 미착수로 넘어왔어요. 지금 "
                    "claim해서 진행해줘.", j["id"])
                summary["auto_reassigned"] += 1
            else:
                if _event_at(hold_key) is not None:
                    continue
                if not budget():
                    break
                if _claim_event(hold_key):
                    reason = ("already_reassigned_unclaimed"
                              if hops >= max_hops else "no_eligible_target")
                    with _lock, db() as conn:
                        conn.execute(
                            "UPDATE jobs SET hold_reason=?, updated_at=?"
                            " WHERE id=? AND status='pending'",
                            (reason, now_iso(), j["id"]))
                        conn.execute(
                            "INSERT INTO job_updates(job_id,agent,type,title,"
                            "body,status,created_at) VALUES(?,?,?,?,?,?,?)",
                            (j["id"], "automation", "progress",
                             "⏸️ 미착수 hold",
                             f"자동 재배정 중지 사유: {reason} "
                             f"({int(age_min)}분 미claim, 담당 "
                             f"{j['to_agent']})", "open", now_iso()))
                    audit("automation", "job_auto_hold", str(j["id"]),
                          f"agent={j['to_agent']} reason={reason} "
                          f"unclaimed={int(age_min)}m")
                    _auto_message(
                        "owner",
                        f"⏸️ 미착수 hold: 일감 #{j['id']} {j['title']}가 "
                        f"{int(age_min)}분째 claim되지 않았고 자동 "
                        f"재배정하지 않았어요 ({reason}). 담당을 정해 "
                        "주세요.", j["id"], push=False)
                    summary["auto_hold"] += 1
    # 1) unsplit stories: remind the assignee, then coordinator splits
    if cfg["rules"]["unsplit"]:
        for j in sorted(live, key=lambda x: x["created_at"] or ""):
            if (j.get("kind") or "task") != "story" or _is_auto_job(j):
                continue
            real_children = [c for c in children.get(j["id"], [])
                             if c["status"] != "cancelled"
                             and not _is_auto_job(c)]
            if real_children:
                continue
            age = _age_hours(j["created_at"], now)
            if age is None or age < cfg["unsplit_remind_hours"]:
                continue
            remind_key = f"unsplit-remind:{j['id']}:{j['created_at']}"
            reminded_at = _event_at(remind_key)
            if reminded_at is None:
                if not budget():
                    break
                if _claim_event(remind_key):
                    _auto_message(
                        j["to_agent"],
                        f"🧩 쪼개기 재알림: 스토리 #{j['id']} "
                        f"{j['title']}에 하위 태스크가 없어요 "
                        f"({_age_text(age)}). 태스크로 쪼개고 담당·"
                        "마감·검수기준을 세팅해줘. 안 쪼개지면 "
                        "코디네이터에게 넘어가요.", j["id"])
                    summary["unsplit_reminded"] += 1
                continue
            grace = (now - reminded_at).total_seconds() / 3600
            if age < cfg["unsplit_escalate_hours"] \
                    or grace < cfg["unsplit_grace_hours"] or not coord:
                continue
            esc_key = f"unsplit-escalate:{j['id']}:{j['created_at']}"
            if _event_at(esc_key) is not None:
                continue
            if not budget():
                break
            if _claim_event(esc_key):
                new_id = spawn_feedback_task(
                    j, "owner", "자동 쪼개기",
                    "담당에게 재알림했는데도 쪼개지지 않은 스토리야. "
                    "코디네이터가 대신 하위 태스크·분업·마감·"
                    "검수기준을 세팅해줘.", assignee=coord)
                if new_id:
                    summary["unsplit_escalated"] += 1
    # 2) stale pending / silent running: 담당 건별 재알림은 상한까지만,
    # 장기 방치 에스컬레이션은 코디네이터·주인에게 묶음 요약 1건으로(#542).
    # 선행 대기·주인 보류는 제외한다. 쿨다운은 bucket(stale_hours 간격).
    if cfg["rules"]["stale"]:
        long_stale = []  # (severity, age, line)
        capped_stale = 0
        for j in sorted(live, key=lambda x: x["created_at"] or ""):
            if _held_or_blocked(j, by_id, held_ids):
                continue
            if j["status"] == "pending":
                age = _age_hours(j["created_at"], now)
                kind_label = "대기"
            else:
                # #885: real work activity, not jobs.updated_at
                age = _age_hours(job_activity_at(j, activity_idx), now)
                kind_label = "진행 중 무소식"
            if age is None or age < cfg["stale_hours"]:
                continue
            bucket = int(age // cfg["stale_hours"])
            key = f"stale-{j['status']}:{j['id']}:{bucket}"
            if _event_at(key) is not None:
                continue
            if not budget():
                break
            if not _claim_event(key):
                continue
            if bucket <= cfg["stale_remind_max"]:
                _auto_message(
                    j["to_agent"],
                    f"⏰ 방치 재알림({bucket}/{cfg['stale_remind_max']}): "
                    f"일감 #{j['id']} {j['title']}가 "
                    f"{kind_label} {_age_text(age)}예요. 착수하거나, "
                    "진행 상황을 블록으로 올리거나, 막혔으면 블로커로 "
                    "이유를 올려줘.", j["id"])
                summary["stale_reminded"] += 1
            else:
                capped_stale += 1  # 상한 도달: 묶음 요약에만 남긴다
            if age >= cfg["stale_escalate_hours"]:
                long_stale.append((_severity(j, age, now), age,
                    f"- #{j['id']} {j['title']} (담당 {j['to_agent']}) "
                    f"{_age_text(age)} 방치"))
        if long_stale:
            long_stale.sort(key=lambda x: (-x[0], -x[1]))
            body = _bundle_body(
                "🚨 장기 방치 에스컬레이션 묶음 요약:",
                [line for _sev, _age, line in long_stale],
                cfg["bundle_top_n"], capped_stale)
            body += "\n재배정이나 취소 판단이 필요한 건만 골라 주세요."
            for target in sorted({coord, "owner"} - {None}):
                _auto_message(target, body, push=target != "owner")
    # 3) long-open decisions / blockers: 결정은 주인에게 묶음 요약 1건,
    # 블로커 담당 재알림은 상한까지만, 장기 블로커는 코디네이터 묶음으로.
    if cfg["rules"]["open_blocks"]:
        decisions = []       # (severity, age, line) -> owner bundle
        long_blockers = []   # (severity, age, line) -> coordinator bundle
        capped_blocks = 0
        for u in sorted(updates, key=lambda x: x["created_at"] or ""):
            if u["type"] not in ("decision", "blocker"):
                continue
            age = _age_hours(u["created_at"], now)
            if age is None or age < cfg["open_block_hours"]:
                continue
            bucket = int(age // cfg["open_block_hours"])
            key = f"open-{u['type']}:{u['id']}:{bucket}"
            if _event_at(key) is not None:
                continue
            if not budget():
                break
            if not _claim_event(key):
                continue
            job = by_id.get(u["job_id"], {})
            sev = _severity(job, age, now) if job else 0
            if u["type"] == "decision":
                decisions.append((sev, age,
                    f"- #{u['job_id']} {job.get('title', '')} "
                    f"「{u['title']}」 {_age_text(age)} 열려 있음"))
            else:
                if bucket <= cfg["block_remind_max"]:
                    _auto_message(
                        job.get("to_agent") or u["agent"],
                        f"⛔ 블로커 재알림({bucket}/{cfg['block_remind_max']}): "
                        f"#{u['job_id']} {job.get('title', '')}의 블로커 "
                        f"「{u['title']}」가 {_age_text(age)} 열려 있어요. "
                        "풀렸으면 해결 표시하고, 아니면 필요한 것을 "
                        "다시 올려줘.", u["job_id"])
                else:
                    capped_blocks += 1
                if age >= cfg["open_block_hours"] * 3:
                    long_blockers.append((sev, age,
                        f"- #{u['job_id']} {job.get('title', '')} "
                        f"「{u['title']}」 {_age_text(age)}"))
            summary["blocks_reminded"] += 1
        if decisions:
            decisions.sort(key=lambda x: (-x[0], -x[1]))
            _auto_message("owner", _bundle_body(
                "🧭 결정 재알림 묶음 요약:",
                [line for _sev, _age, line in decisions],
                cfg["bundle_top_n"])
                + "\n인박스에서 승인/반려하면 팀이 바로 움직여요.",
                push=False)
        if long_blockers and coord:
            long_blockers.sort(key=lambda x: (-x[0], -x[1]))
            _auto_message(coord, _bundle_body(
                "⛔ 장기 블로커 묶음 요약:",
                [line for _sev, _age, line in long_blockers],
                cfg["bundle_top_n"], capped_blocks)
                + "\n코디네이터 개입이 필요한 건만 골라 주세요.")
    summary["actions"] = actions[0]
    return summary


def _automation_loop():
    delay = _env_num("GW_AUTOMATION_INITIAL_DELAY_SEC", 30)
    time.sleep(max(0, delay))
    while True:
        try:
            run_automation()
        except Exception:
            pass  # a failed sweep must never kill the gateway
        time.sleep(max(30, harness_config()["interval_sec"]))



DASHBOARD = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>에이전트 협업 게이트웨이</title>
<style>
body{font-family:system-ui,sans-serif;margin:0;background:#111418;color:#e8eaed}
header{padding:16px 20px;border-bottom:1px solid #2a2f36;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
h1{font-size:18px;margin:0}
main{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;padding:16px}
section{background:#1a1e24;border:1px solid #2a2f36;border-radius:12px;padding:14px}
h2{font-size:14px;margin:0 0 10px;color:#9aa3ad}
.agent{display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px solid #23282f}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:#5f6368;margin-right:7px}
.on{background:#34a853}
.job,.msg{padding:8px 0;border-bottom:1px solid #23282f;font-size:14px}
.meta{color:#9aa3ad;font-size:12px}
.badge{border:1px solid #3c434c;border-radius:99px;padding:1px 8px;font-size:12px}
input,button{background:#23282f;color:#e8eaed;border:1px solid #3c434c;border-radius:8px;padding:7px 10px}
</style></head><body>
<header><h1>🥒 에이전트 협업 게이트웨이</h1>
<span id="auth"></span></header>
<main>
<section><h2>에이전트</h2><div id="agents">불러오는 중…</div></section>
<section><h2>일감</h2><div id="jobs">불러오는 중…</div></section>
<section><h2>협업방 메시지</h2><div id="msgs">불러오는 중…</div></section>
</main>
<script>
let token = localStorage.getItem('gw_token') || '';
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function api(path){
  const r = await fetch(path,{headers:{Authorization:'Bearer '+token}});
  if(r.status===401){ token=''; localStorage.removeItem('gw_token'); renderAuth(); throw new Error('unauthorized'); }
  return r.json();
}
function renderAuth(){
  document.getElementById('auth').innerHTML = token
    ? '<span class="meta">연결됨</span> <button onclick="logout()">토큰 지우기</button>'
    : '<input id="tok" type="password" placeholder="Bearer 토큰" size="28"> <button onclick="login()">연결</button>';
}
function login(){ token=document.getElementById('tok').value.trim(); localStorage.setItem('gw_token',token); renderAuth(); refresh(); }
function logout(){ token=''; localStorage.removeItem('gw_token'); renderAuth(); }
async function refresh(){
  if(!token) return;
  try{
    const [a,j,m] = await Promise.all([api('/agents'),api('/jobs?limit=30'),api('/collab/messages?limit=30')]);
    document.getElementById('agents').innerHTML = a.agents.map(x=>
      `<div class="agent"><span><span class="dot ${x.online?'on':''}"></span>${esc(x.name)} <span class="meta">${esc(x.id)}</span></span>
       <span class="badge">${esc(x.status)}${x.current_job?' · #'+x.current_job:''}</span></div>
       <div class="meta">마지막 신호: ${esc(x.last_seen||'없음')}</div>`).join('');
    document.getElementById('jobs').innerHTML = j.jobs.length ? j.jobs.map(x=>
      `<div class="job"><b>#${x.id} ${esc(x.title)}</b> <span class="badge">${esc(x.status)}</span>
       <div class="meta">${esc(x.from_agent)} → ${esc(x.to_agent)} · ${esc(x.created_at)}</div>
       ${x.result?`<div>${esc(x.result)}</div>`:''}${x.error?`<div>${esc(x.error)}</div>`:''}</div>`).join('')
      : '<div class="meta">일감이 없어요</div>';
    document.getElementById('msgs').innerHTML = m.messages.length ? m.messages.slice().reverse().map(x=>
      `<div class="msg"><b>${esc(x.from_agent)}</b>${x.to_agent?' → '+esc(x.to_agent):''} <span class="meta">${esc(x.created_at)}</span>
       <div>${esc(x.body)}</div></div>`).join('')
      : '<div class="meta">메시지가 없어요</div>';
  }catch(e){ /* unauthorized handled in api() */ }
}
renderAuth(); refresh(); setInterval(refresh, 5000);
</script></body></html>"""



# -- insights: bottleneck detection + plain-language status ---------------
# The fifth pillar: manage goals the agile way, unblock work, and explain
# "where are we?" in sentences a human can read, not raw counts.

def _parse_ts(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _age_hours(value, now):
    ts = _parse_ts(value)
    return (now - ts).total_seconds() / 3600 if ts else None


def _age_text(hours):
    if hours is None:
        return "언제부터인지 몰라요"
    if hours < 1:
        return "방금"
    if hours < 24:
        return f"{int(hours)}시간째"
    return f"{int(hours // 24)}일째"


# --- #885: shared presence, load and activity helpers ---------------------

def _agent_online_ts(agent, now_ts):
    """Online = last signal inside AGENT_ONLINE_SECONDS (single source)."""
    seen = _parse_ts((agent or {}).get("last_seen"))
    return bool(seen and seen.timestamp() > now_ts - AGENT_ONLINE_SECONDS)


def agent_online(agent, now=None):
    now = now or datetime.now(timezone.utc).astimezone()
    return _agent_online_ts(agent, now.timestamp())


def agent_offline(agent, now=None):
    """Offline for assignment/reassignment: no signal ever, or silent for
    max(15 min, 3 x poll) (decision #3069 draft)."""
    now = now or datetime.now(timezone.utc).astimezone()
    seen = _parse_ts((agent or {}).get("last_seen"))
    if seen is None:
        return True
    return seen.timestamp() <= now.timestamp() - AGENT_OFFLINE_SECONDS


def _poll_stale_for(agent, pending_work, now_ts, unknown_is_stale=True):
    """Has pending work but has not polled GET /jobs inside the polling
    window. With unknown_is_stale=False a missing last_poll_at is not
    treated as proof of stale polling (used when blocking new assignments
    for legacy fixtures that never polled)."""
    if not pending_work:
        return False
    lp = _parse_ts((agent or {}).get("last_poll_at"))
    if lp is None:
        return bool(unknown_is_stale)
    return lp.timestamp() <= now_ts - AGENT_POLL_STALE_SECONDS


def _work_load(jobs):
    """Open load per assignee. Goals are containers and harness-generated
    jobs ([자동 쪼개기]/[자동 검수]/auto- keys) are system overhead, not
    assigned workload, so neither counts towards capacity (5) or load."""
    pending, running, total = {}, {}, {}
    for j in jobs:
        if j["status"] not in ("pending", "running", "claimed"):
            continue
        if (j.get("kind") or "task") == "goal":
            continue
        if _is_auto_job(j):
            continue
        aid = j["to_agent"]
        total[aid] = total.get(aid, 0) + 1
        if j["status"] == "pending":
            pending[aid] = pending.get(aid, 0) + 1
        else:
            running[aid] = running.get(aid, 0) + 1
    return pending, running, total


def eligible_reassign_targets(jobs, agents, now_ts, exclude=None):
    """Executors that may receive a reassigned job: online, not
    error/blocked, actually polling, and below capacity (5 open work
    items). No offline / overloaded fallback: when nobody qualifies the
    caller gets an empty list and holds instead (#2754 A안)."""
    pending_n, _running_n, total_n = _work_load(jobs)
    out = []
    for a in agents:
        aid = a.get("id")
        if not aid or aid in NON_WORKING_AGENTS or aid == exclude:
            continue
        can = a.get("can_work")
        if can is not None and not can:
            continue
        if a.get("status") in ("error", "blocked"):
            continue
        seen = _parse_ts(a.get("last_seen"))
        if not seen or seen.timestamp() <= now_ts - AGENT_ONLINE_SECONDS:
            continue
        if _poll_stale_for(a, pending_n.get(aid, 0), now_ts,
                           unknown_is_stale=True):
            continue
        if total_n.get(aid, 0) >= READY_QUEUE_CAPACITY:
            continue
        out.append((0 if a.get("status") == "idle" else 1,
                    total_n.get(aid, 0), -seen.timestamp(), aid, a))
    out.sort(key=lambda x: x[:4])
    return [x[4] for x in out]


def assignee_block_reason(agent_row, open_work, pending_work, now_ts):
    """Why a new job must not be assigned to this executor now, or None.
    A row that never sent any signal (last_seen NULL) is allowed for
    backwards compatibility (fresh fixtures/auto-provisioned agents);
    once a signal exists, offline / error / stale polling / full load
    block the assignment unless the caller passes allow_offline + reason."""
    if not agent_row:
        return None
    if agent_row.get("status") == "error":
        return "assignee_error"
    seen = _parse_ts(agent_row.get("last_seen"))
    if seen is None:
        return None
    if seen.timestamp() <= now_ts - AGENT_OFFLINE_SECONDS:
        return "assignee_offline"
    if pending_work and _poll_stale_for(agent_row, pending_work, now_ts,
                                        unknown_is_stale=False):
        return "assignee_poll_stale"
    if open_work >= READY_QUEUE_CAPACITY:
        return "assignee_capacity_full"
    return None


def job_activity_index(updates):
    """job_id -> [created_at] of every execution block on the job."""
    idx = {}
    for u in updates or []:
        if u.get("created_at"):
            idx.setdefault(u.get("job_id"), []).append(u["created_at"])
    return idx


def job_activity_at(job, activity_index=None):
    """Last real work signal for a job: claim time or a block posted on
    it. A title-only PATCH bumps jobs.updated_at but is NOT work, so it
    never clears stalled; a fresh progress/output block does."""
    if job.get("status") in ("pending", "pending_approval"):
        return job.get("created_at")
    stamps = []
    if job.get("claimed_at"):
        stamps.append(job["claimed_at"])
    if activity_index is not None:
        stamps.extend(activity_index.get(job["id"], []))
    stamps = [s for s in stamps if _parse_ts(s)]
    if not stamps:
        return job.get("updated_at") or job.get("created_at")
    return max(stamps, key=lambda s: _parse_ts(s))


def _non_space_len(text):
    return len(re.sub(r"\s+", "", str(text or "")))


def substantive_output(update):
    """A real deliverable: an http(s) link, an uploaded file, or a body
    with at least OUTPUT_MIN_CHARS non-space characters."""
    url = str(update.get("url") or "").strip()
    if url.startswith(("http://", "https://")):
        return True
    if str(update.get("file_path") or "").strip() \
            or str(update.get("file_name") or "").strip():
        return True
    return _non_space_len(update.get("body")) >= OUTPUT_MIN_CHARS


def authorized_output(update, job):
    """Only the assignee's (or owner's) output can satisfy the gate."""
    return update.get("agent") in (job.get("to_agent"), "owner")


def apply_reassign(conn, actor, job, target, ts, handoff=None):
    """Move one job in-place: id, conversation, attachments, due date
    and history all stay on the same job row; only the assignee (and,
    for a running handoff, status back to pending) changes. Caller holds
    _lock and the transaction. Shared by the HTTP handlers and the
    automatic #2754 re-assignment sweep."""
    old = job["to_agent"]
    was_running = job["status"] in ("running", "claimed")
    conn.execute(
        "UPDATE jobs SET to_agent=?, status=?, claimed_at=?,"
        " updated_at=?, version=COALESCE(version,1)+1 WHERE id=?",
        (target, "pending" if was_running else job["status"],
         None if was_running else job.get("claimed_at"), ts, job["id"]))
    lines = [f"담당 변경: {old} → {target} (변경자 {actor})",
             "일감 번호·대화·첨부·마감·기존 이력은 그대로 유지돼요."]
    if was_running and handoff:
        if handoff.get("last_result"):
            lines.append(f"마지막 결과: {handoff['last_result']}")
        if handoff.get("resume_point"):
            lines.append(f"재개 지점: {handoff['resume_point']}")
        if handoff.get("note"):
            lines.append(f"인수인계 메모: {handoff['note']}")
    cur = conn.execute(
        "INSERT INTO job_updates(job_id,agent,type,title,body,"
        "status,created_at) VALUES(?,?,?,?,?,?,?)",
        (job["id"], actor, "progress",
         "🔀 담당 변경" + (" (인수인계)" if was_running else ""),
         "\n".join(lines), "open", ts))
    return cur.lastrowid


def compute_insights():
    now = datetime.now(timezone.utc).astimezone()
    today = now.date()
    with db() as conn:
        jobs = [row_dict(r) for r in conn.execute("SELECT * FROM jobs")]
        updates = [row_dict(r) for r in conn.execute(
            "SELECT * FROM job_updates ORDER BY id")]
        agents = [row_dict(r) for r in conn.execute("SELECT * FROM agents")]
        messages = [row_dict(r) for r in conn.execute(
            "SELECT * FROM messages ORDER BY id")]
    by_id = {j["id"]: j for j in jobs}
    agent_name = {a["id"]: a["name"] for a in agents}
    agent_by_id = {a["id"]: a for a in agents}
    now_ts = now.timestamp()
    open_statuses = ("pending_approval", "pending", "claimed", "running")
    live = [j for j in jobs if j["status"] in open_statuses]
    children = {}
    for j in jobs:
        if j.get("parent_id"):
            children.setdefault(j["parent_id"], []).append(j)

    def descendants(job):
        out, stack = [], list(children.get(job["id"], []))
        while stack:
            cur = stack.pop()
            if cur["status"] == "cancelled":
                continue
            out.append(cur)
            stack.extend(children.get(cur["id"], []))
        return out

    open_blockers = [u for u in updates
                     if u["type"] == "blocker" and u["status"] == "open"
                     and (by_id.get(u["job_id"]) or {}).get("status")
                     not in TERMINAL_JOB_STATUSES]
    open_decisions = [u for u in updates
                      if u["type"] == "decision" and u["status"] == "open"
                      and (by_id.get(u["job_id"]) or {}).get("status")
                      not in TERMINAL_JOB_STATUSES]
    stale_decisions = [u for u in open_decisions
                       if (_age_hours(u["created_at"], now) or 0) >= 24]
    overdue = [j for j in live if j.get("due_date")
               and j["due_date"] < today.isoformat()]
    # #885: stalled is based on real work activity (claim or a block
    # posted on the job), not jobs.updated_at — a title PATCH must not
    # clear it, a fresh progress/output block must.
    activity_idx = job_activity_index(updates)
    stalled_age = {}
    for j in live:
        if j["status"] not in ("claimed", "running"):
            continue
        age = _age_hours(job_activity_at(j, activity_idx), now) or 0
        if age >= 48:
            stalled_age[j["id"]] = age
    stalled = [j for j in live if j["id"] in stalled_age]
    # Executor went silent while a job is running/claimed: surface it
    # after SILENT_RUNNING_MINUTES instead of waiting 48h (dead-executor
    # blind spot). Older ones (>=48h) stay in `stalled` as before.
    offline_running = []
    for j in live:
        if j["status"] not in ("claimed", "running"):
            continue
        act_age = _age_hours(job_activity_at(j, activity_idx), now) or 0
        if act_age >= 48 or act_age < SILENT_RUNNING_MINUTES / 60:
            continue
        a = agent_by_id.get(j["to_agent"])
        if a and not agent_online(a, now):
            offline_running.append((j, act_age))
    eligible_targets = eligible_reassign_targets(jobs, agents, now_ts)
    # Normal waits point to the predecessor. Failed, cancelled or missing
    # predecessors need an actionable card on the downstream job.
    waiting_on = {}
    broken_waits = {}
    dep_blocked = 0
    broken_states = {"failed": "실패", "cancelled": "취소", "missing": "없음"}
    for j in live:
        if j["status"] not in ("pending", "pending_approval"):
            continue
        blockers = _unmet_dependencies(_blocked_ids(j), by_id.get)
        dep_blocked += bool(blockers)
        for bid, state in blockers.items():
            if state in broken_states:
                broken_waits.setdefault(j["id"], {})[bid] = state
            else:
                waiting_on.setdefault(bid, []).append(j)
    # agent load
    load = {}
    for j in live:
        load[j["to_agent"]] = load.get(j["to_agent"], 0) + 1
    loads = sorted(load.values())
    median = loads[len(loads) // 2] if loads else 0
    overloaded = {aid: n for aid, n in load.items()
                  if aid != "owner" and n >= 5
                  and (median == 0 or n >= 2 * max(median, 1))}
    outputs_by_job = {}
    for u in updates:
        if u["type"] == "output":
            outputs_by_job.setdefault(u["job_id"], []).append(u)
    review_waiting = [j for j in live if (j.get("kind") or "task") == "story"
                      and outputs_by_job.get(j["id"])]
    unsplit = [j for j in live if (j.get("kind") or "task") == "story"
               and not _is_auto_job(j)
               and not [c for c in children.get(j["id"], [])
                        if c["status"] != "cancelled"
                        and not _is_auto_job(c)]]

    bottlenecks = []

    def add(btype, severity, title, detail, suggestion,
            job_id=None, agent=None, count=1, **extra):
        bottlenecks.append({
            "type": btype, "severity": severity, "title": title,
            "detail": detail, "suggestion": suggestion,
            "job_id": job_id, "agent": agent, "count": count, **extra})

    # #885: silent executor with running work — never wait 48h for it.
    for j, act_age in sorted(offline_running, key=lambda x: -x[1]):
        target = next((t["id"] for t in eligible_targets
                       if t["id"] != j["to_agent"]), None)
        add("offline_running_agent", 4,
            f"📵 {agent_name.get(j['to_agent'], j['to_agent'])}가 오프라인인데 "
            f"진행 중 일감이 멈춰 있어요: {j['title']}",
            f"#{j['id']} 담당 {agent_name.get(j['to_agent'], j['to_agent'])}의 "
            f"마지막 신호가 끊겼고, 작업 신호도 {_age_text(act_age)} "
            "없어요.",
            "담당이 돌아오면 이어서 하게 두거나, 온라인 실행기로 "
            "재배정하거나 hold로 표시해 주세요.",
            job_id=j["id"], agent=j["to_agent"], count=1,
            suggested_agent=target, recommended_action="hold_or_reassign",
            inactive_hours=round(act_age, 2))
    # #2754: unclaimed jobs held by automation (unresponsive / no target).
    for j in live:
        if j["status"] != "pending" or not j.get("hold_reason"):
            continue
        add("unclaimed_hold", 3,
            f"⏸️ 미착수 hold: {j['title']}",
            f"#{j['id']} 담당 {agent_name.get(j['to_agent'], j['to_agent'])} — "
            "자동 재배정을 멈췄어요 (" + ("받을 실행기 없음" if
            j.get("hold_reason") == "no_eligible_target" else
            "자동 재배정 후에도 미응답") + ").",
            "주인이 담당을 정하거나 온라인 실행기가 생기면 다시 "
            "배정해 주세요. hold 상태는 자동으로 다시 옮기지 않아요.",
            job_id=j["id"], agent=j["to_agent"],
            hold_reason=j.get("hold_reason"))
    # Instruction follow-ups nobody claimed: "대기 중" must mean the
    # agent can actually start, so stale pending instructions surface
    # as their own bottleneck with a renotify path in the feed.
    for j in live:
        if j["status"] != "pending":
            continue
        if not (j["title"] or "").startswith(("[이어받기]", "[피드백 반영]")):
            continue
        age = _age_hours(j["created_at"], now)
        if age is None or age < 0.5:
            continue
        add("stale_instruction", 4,
            f"⏰ 지시가 아직 착수 안 됐어요: {j['title'][:70]}",
            f"#{j['id']} 담당 {agent_name.get(j['to_agent'], j['to_agent'])}, "
            f"{int(age * 60)}분째 대기 중이에요.",
            "피드에서 재알림을 보내거나, 대기 중인 다른 에이전트에게 "
            "다시 지시해 주세요.",
            job_id=j["id"], agent=j["to_agent"])
    for u in open_blockers:
        job = by_id.get(u["job_id"], {})
        age = _age_hours(u["created_at"], now)
        add("blocker", 5 if (age or 0) >= 24 else 4,
            f"⛔ 멈춰 있어요: {u['title'] or job.get('title', '')}",
            f"#{u['job_id']} {job.get('title', '')} — {_age_text(age)} "
            f"멈춰 있어요. {(u['body'] or '')[:120]}",
            "필요한 것을 채워주거나, 인박스에서 해결됨으로 표시하면 "
            "담당 에이전트가 바로 이어서 일해요.",
            job_id=u["job_id"], agent=u["agent"])
    for u in stale_decisions:
        job = by_id.get(u["job_id"], {})
        age = _age_hours(u["created_at"], now)
        add("stale_decision", 4,
            f"🧭 결정이 {_age_text(age)} 기다리고 있어요: {u['title']}",
            f"#{u['job_id']} {job.get('title', '')} — 결정이 없으면 "
            "이 일은 앞으로 못 가요.",
            "인박스에서 승인/반려 한 번이면 바로 진행돼요. "
            "권장안이 적혀 있으면 그걸 따라도 돼요.",
            job_id=u["job_id"], agent=u["agent"])
    for j in overdue:
        add("overdue", 5 if (j.get("kind") in ("goal", "epic")) else 4,
            f"📅 마감이 지났어요: {j['title']}",
            f"#{j['id']} 마감 {j['due_date']}, 담당 "
            f"{agent_name.get(j['to_agent'], j['to_agent'])}. "
            "아직 끝나지 않았어요.",
            "담당에게 현재 상태를 묻거나, 마감을 현실적으로 다시 잡아주세요. "
            "의견 한 줄이면 재계획 일감이 자동 생성돼요.",
            job_id=j["id"], agent=j["to_agent"])
    for j in stalled:
        age = stalled_age.get(j["id"])
        add("stalled", 4 if (age or 0) >= 24 * 7 else 3,
            f"🐌 진행 중인데 소식이 없어요: {j['title']}",
            f"#{j['id']} 담당 {agent_name.get(j['to_agent'], j['to_agent'])}, "
            f"{_age_text(age)} 업데이트가 없어요.",
            "담당이 멈췄는지 확인이 필요해요. 질문을 남기거나 "
            "다른 에이전트에게 넘기는 걸 고려하세요.",
            job_id=j["id"], agent=j["to_agent"])
    for jid, blockers in sorted(broken_waits.items()):
        job = by_id[jid]
        ids_and_states = list(blockers.items())
        reasons = ", ".join(f"#{bid} ({broken_states[state]})"
                            for bid, state in ids_and_states[:8])
        if len(ids_and_states) > 8:
            reasons += f" 외 {len(ids_and_states) - 8}건"
        add("dependency_unavailable", 4,
            f"🔒 선행 일감을 확인해야 해요: {job['title']}",
            f"#{jid} 착수 대기 · 선행 {reasons}",
            "아래 일감에서 선행 조건을 확인하세요. 운영자가 유효한 선행으로 "
            "교체하거나 더 이상 필요 없는 조건만 해제해야 해요.",
            job_id=jid, agent=job["to_agent"],
            dependencies=[{"id": bid, "status": state}
                          for bid, state in ids_and_states])
    for bid, waiters in sorted(waiting_on.items(),
                               key=lambda kv: -len(kv[1])):
        blocker = by_id[bid]
        add("dependency", 3 if len(waiters) >= 2 else 2,
            f"🔒 선행 일감 때문에 {len(waiters)}건이 기다려요",
            f"#{bid} {blocker['title']} "
            f"({agent_name.get(blocker['to_agent'], blocker['to_agent'])})가 "
            "끝나야 다음 일이 시작돼요.",
            "이 선행 일감을 먼저 끝내는 게 전체 속도를 올려요. "
            "우선순위를 올려주세요.",
            job_id=bid, agent=blocker["to_agent"], count=len(waiters))
    for aid, n in sorted(overloaded.items(), key=lambda kv: -kv[1]):
        add("overload", 3,
            f"🏋️ {agent_name.get(aid, aid)}에게 일이 몰려 있어요",
            f"열린 일감이 {n}건이에요. 다른 에이전트보다 훨씬 많아요.",
            "일부를 다른 에이전트에게 나눠주면 전체가 빨라져요. "
            "기획 하네스로 재배정을 요청해보세요.",
            agent=aid, count=n)
    for j in review_waiting:
        latest = outputs_by_job[j["id"]][-1]
        age = _age_hours(latest["created_at"], now)
        add("review_waiting", 3 if (age or 0) >= 48 else 2,
            f"👀 검수만 남았어요: {j['title']}",
            f"#{j['id']} 아웃풋이 올라온 지 {_age_text(age)} 됐는데 "
            "아직 완료 처리가 안 됐어요.",
            "아웃풋을 확인하고 괜찮으면 완료를, 아니면 수정 의견을 "
            "남겨주세요. 검수가 끝나면 다음 단계가 열려요.",
            job_id=j["id"], agent=j["to_agent"])
    for j in unsplit:
        add("unsplit_story", 2,
            f"🧩 아직 쪼개지지 않은 스토리: {j['title']}",
            f"#{j['id']} 담당 {agent_name.get(j['to_agent'], j['to_agent'])}. "
            "하위 태스크가 없어서 진행 상황을 볼 수 없어요.",
            "의견으로 쪼개기를 요청하면 담당이 태스크·배정·마감을 "
            "세팅해요.",
            job_id=j["id"], agent=j["to_agent"])
    # work sharing: working but no current job shared on the board
    unshared_agents = 0
    if harness_config()["rules"].get("work_sharing", True):
        cooldown = max(1.0, harness_config().get(
            "work_sharing_cooldown_hours", 6))
        for a in sorted(agents, key=lambda x: x["id"]):
            if not working_without_job(a, now, by_id):
                continue
            unshared_agents += 1
            running_n = sum(1 for j in live
                            if j["to_agent"] == a["id"]
                            and j["status"] in ("claimed", "running"))
            pending_n = sum(1 for j in live
                            if j["to_agent"] == a["id"]
                            and j["status"] == "pending")
            # the sweep's own ledger: when the next warning is due and
            # whether this is a repeat (same rule, _work_sharing_state)
            state = _work_sharing_state(a["id"], now, cooldown)
            repeated = state["repeated"]
            last = state["last"]
            if last is None:
                note = "아직 알림을 보내지 않았어요."
            else:
                ago = (now - last).total_seconds() / 3600
                note = ("알림을 방금 보냈어요." if ago < 1 / 60 else
                        f"알림을 보낸 지 {_elapsed_text(ago)} 지났어요.")
                if state["due"]:
                    note += " 다음 알림이 예정돼 있어요."
                elif cooldown - ago < 1 / 60:
                    note += " 다음 알림이 곧 가요."
                else:
                    note += (f" 다음 알림은 "
                             f"{_elapsed_text(cooldown - ago)} 뒤예요.")
                if repeated:
                    note += " 반복 경고예요."
            add("working_without_job", 4 if repeated else 3,
                f"⚠️ 일감 없이 일하는 중: {a['name']}",
                f"{a['name']}가 일하는 중인데 현재 일감이 없어요. "
                f"진행 중으로 잡힌 일감 {running_n}건, 대기 {pending_n}건"
                "이 있지만 지금 뭘 하는지 공유가 안 돼요. " + note,
                "하던 일을 일감으로 등록하거나 기존 일감을 claim하고, "
                "heartbeat에 current_job을 넣어 공유하게 해주세요. "
                + ("자동 알림도 보냈어요." if last else "자동 알림이 곧 가요."),
                agent=a["id"], count=1, running_jobs=running_n,
                pending_jobs=pending_n, repeated=repeated,
                last_warned_at=last.isoformat() if last else None,
                next_warn_at=(last + timedelta(hours=cooldown)).isoformat()
                if last else None)
    # offline/error agents with pending work (#885): offline = max(15m,
    # 3x poll) or error. Suggested target comes from the same eligibility
    # rule as auto-reassignment: online, polling, below capacity (5), no
    # overloaded fallback — None when nobody qualifies.
    offline_agents = 0
    if harness_config()["rules"]["offline_reassign"]:
        pending_by = {}
        for j in live:
            if j["status"] == "pending" and (j.get("kind") or "task") != "goal":
                pending_by.setdefault(j["to_agent"], []).append(j)
        for a in agents:
            pend = pending_by.get(a["id"], [])
            if a["id"] == "owner" or not pend:
                continue
            online = agent_online(a, now)
            if not (a.get("status") == "error" or agent_offline(a, now)):
                continue
            offline_agents += 1
            oldest = max((_age_hours(j["created_at"], now) or 0)
                         for j in pend)
            state_label = "오류 상태" if a.get("status") == "error" \
                else "오프라인"
            suggested = next((t["id"] for t in eligible_targets
                              if t["id"] != a["id"]), None)
            add("offline_agent",
                4 if len(pend) >= 5 or oldest >= 72 else 3,
                f"📴 {a['name']}가 {state_label}인데 대기 일감이 "
                f"{len(pend)}건 쌓여 있어요",
                f"가장 오래된 건 {_age_text(oldest)} 대기 중이에요. "
                "담당이 돌아오기 전에는 아무도 착수하지 못해요.",
                "온라인·용량 내 실행기로 재배정하면 바로 굴러가요. "
                "30분 미착수는 자동 재배정 정책(#2754)이 처리해요.",
                agent=a["id"], count=len(pend),
                job_ids=[j["id"] for j in pend],
                suggested_agent=suggested,
                agent_status=a.get("status"), online=online)
    # #885: status=working left behind by an agent whose heartbeat stopped
    # is surfaced instead of silently vanishing after the online window.
    stale_working = 0
    for a in sorted(agents, key=lambda x: x["id"]):
        if a["id"] in NON_WORKING_AGENTS:
            continue
        if a.get("status") == "working" and not agent_online(a, now):
            stale_working += 1
            add("stale_working", 2,
                f"⚠️ 상태가 working으로 남아 있어요: {a['name']}",
                "마지막 신호가 끊긴 뒤에도 DB 상태가 working 그대로예요. "
                "실제로는 오프라인이라 병목·알림에서 빠질 수 있어요.",
                "에이전트가 다시 heartbeat를 보내거나 idle로 정리하게 "
                "해주세요.", agent=a["id"], count=1)
    # duplicate candidates + orphan follow-ups (dedupe harness)
    dup_count = orphan_count = 0
    if harness_config()["rules"].get("dedupe", True):
        try:
            with db() as conn:
                dismissed = {r[0][len("dup-dismiss:"):] for r in conn.execute(
                    "SELECT key FROM automation_events"
                    " WHERE key LIKE 'dup-dismiss:%'")}
        except sqlite3.Error:
            dismissed = set()
        for p in duplicate_pairs(jobs, dismissed):
            dup_count += 1
            keep, dup = p["keep"], p["dup"]
            add("duplicate_candidate", 3,
                f"👯 겹치는 일감 후보: #{keep['id']}와 #{dup['id']}",
                f"#{keep['id']} {keep['title']} / #{dup['id']} "
                f"{dup['title']} — 제목 유사도 "
                f"{int(p['similarity'] * 100)}%예요.",
                "같은 일이면 병합해서 하나로 합치고, 다른 일이면 "
                "둘 다 유지로 표시해 주세요. 자동 병합은 안 해요.",
                job_id=dup["id"], agent=dup["to_agent"],
                duplicate_of=keep["id"], similarity=p["similarity"])
        for j in live:
            if not (j["title"] or "").startswith(FOLLOWUP_PREFIXES):
                continue
            ref = _source_ref(j)
            source = by_id.get(ref) if ref else None
            if not source or source["status"] not in ("done", "cancelled"):
                continue
            if source["status"] == "done" \
                    and (j["title"] or "").startswith("[자동 검수]"):
                continue  # review after completion is the intended flow
            orphan_count += 1
            add("orphan_followup", 3,
                f"🧹 원본이 끝난 후속 일감: {j['title'][:70]}",
                f"#{j['id']}의 원본 #{ref} {source['title']}는 이미 "
                f"{'완료' if source['status'] == 'done' else '취소'}됐어요.",
                "더 필요 없으면 후속 일감을 취소해 주세요. "
                "자동으로는 안 지워요.",
                job_id=j["id"], agent=j["to_agent"], source_job_id=ref)
    bottlenecks.sort(key=lambda b: (-b["severity"], b["job_id"] or 0))

    # Comment feed per bottleneck: owner instructions, follow-up jobs,
    # agent execution blocks and collab replies, chronological. This is
    # what the dashboard renders under each bottleneck card so the owner
    # can see what was asked and how it is being handled.
    def _feed_for(b):
        items = []
        jid, agent = b.get("job_id"), b.get("agent")
        related, followups = set(), set()
        if jid and jid in by_id:
            related.add(jid)
            related.update(d["id"] for d in descendants(by_id[jid]))
            pat = re.compile(r"\\[(이어받기|피드백 반영)\\] #%d\\b" % jid)
            if (by_id[jid]["title"] or "").startswith(
                    ("[이어받기]", "[피드백 반영]")):
                followups.add(jid)
            for j in jobs:
                if pat.match(j["title"] or ""):
                    followups.add(j["id"])
                    related.add(j["id"])
                    related.update(d["id"] for d in descendants(j))
        marker = f"[병목 지시] {b['title']}"
        seen_instruction = False
        for m in messages:
            body = m.get("body") or ""
            hit = m.get("job_id") in related or marker in body
            if (not hit and not jid and agent and seen_instruction
                    and m.get("job_id") is None
                    and m.get("from_agent") == agent
                    and m.get("to_agent") in (None, "owner")):
                hit = True  # agent collab reply after the instruction
            if not hit:
                continue
            if marker in body:
                seen_instruction = True
            items.append({
                "kind": "instruction" if "[병목 지시]" in body else "message",
                "at": m["created_at"], "agent": m["from_agent"],
                "to_agent": m.get("to_agent"), "job_id": m.get("job_id"),
                "title": "", "body": body[:600], "status": None})
        for u in updates:
            if u["job_id"] in related:
                items.append({
                    "kind": "update", "at": u["created_at"],
                    "agent": u["agent"], "to_agent": None,
                    "job_id": u["job_id"], "title": u.get("title") or "",
                    "body": (u.get("body") or "")[:600],
                    "status": u.get("status"), "update_type": u["type"],
                    "update_id": u["id"], "url": u.get("url"),
                    "file_name": u.get("file_name"),
                    "resolution": u.get("resolution")})
        for j in jobs:
            if j["id"] in followups:
                stale = None
                if j["status"] == "pending":
                    try:
                        age = (datetime.now().astimezone()
                               - datetime.fromisoformat(j["created_at"])
                               ).total_seconds() / 60
                        if age >= 30:
                            stale = int(age)
                    except (ValueError, TypeError):
                        pass
                items.append({
                    "kind": "job", "at": j["created_at"],
                    "agent": j["to_agent"], "to_agent": j["to_agent"],
                    "job_id": j["id"], "title": j["title"],
                    "body": (j.get("result") or j.get("error") or "")[:600],
                    "status": j["status"], "stale_minutes": stale,
                    "warning": (f"아직 착수 안 함 · {stale}분째 대기 중"
                                if stale else None)})
        rank = {"instruction": 0, "message": 1, "job": 2, "update": 3}
        items.sort(key=lambda x: (x["at"] or "", rank.get(x["kind"], 9)))
        return items

    for b in bottlenecks:
        feed = _feed_for(b)
        b["feed_count"] = len(feed)
        b["feed"] = feed[-30:]


    # goal progress + status distribution (for stacked bars)
    blocked_job_ids = {u["job_id"] for u in open_blockers}
    goals = []
    for g in [j for j in jobs if (j.get("kind") or "task") == "goal"
              and j["status"] != "cancelled"]:
        sub = descendants(g)
        dist = {"done": 0, "running": 0, "pending": 0, "blocked": 0}
        for j in sub:
            if j["id"] in blocked_job_ids and j["status"] in open_statuses:
                dist["blocked"] += 1
            elif j["status"] == "done":
                dist["done"] += 1
            elif j["status"] in ("claimed", "running"):
                dist["running"] += 1
            elif j["status"] in ("pending", "pending_approval"):
                dist["pending"] += 1
        total = sum(dist.values())
        goals.append({
            "id": g["id"], "title": g["title"], "tf": g.get("tf"),
            "status": g["status"], "total": total, **dist,
            "pct": round(100 * dist["done"] / total) if total else 0,
            "healthy": dist["blocked"] == 0 and dist["running"] > 0})
    goals.sort(key=lambda g: g["id"])

    agent_load = [{
        "id": a["id"], "name": a["name"], "icon": a.get("icon"),
        "status": a.get("status"), "open": load.get(a["id"], 0),
        "done": sum(1 for j in jobs
                    if j["to_agent"] == a["id"] and j["status"] == "done"),
        "overloaded": a["id"] in overloaded,
    } for a in agents if a["id"] != "owner"]
    agent_load.sort(key=lambda a: -a["open"])

    # sprints: group, completion, points
    sprint_map = {}
    for j in jobs:
        if not j.get("sprint") or j["status"] == "cancelled":
            continue
        sp = sprint_map.setdefault(j["sprint"], {
            "name": j["sprint"], "total": 0, "done": 0,
            "points_total": 0, "points_done": 0})
        sp["total"] += 1
        sp["points_total"] += j.get("points") or 0
        if j["status"] == "done":
            sp["done"] += 1
            sp["points_done"] += j.get("points") or 0
    sprints = sorted(sprint_map.values(),
                     key=lambda sp: (sp["done"] == sp["total"], sp["name"]))
    for sp in sprints:
        sp["pct"] = round(100 * sp["done"] / sp["total"]) if sp["total"] else 0
    current_sprint = next(
        (sp for sp in sprints if "이번" in sp["name"]
         or "current" in sp["name"].lower()),
        next((sp for sp in sprints if sp["done"] < sp["total"]), None))

    # last-7-days completions (burndown-ish trend)
    trend = []
    for back in range(6, -1, -1):
        day = today - timedelta(days=back)
        count = 0
        for j in jobs:
            if j["status"] != "done":
                continue
            ts = _parse_ts(j.get("finished_at") or j.get("updated_at"))
            if ts and ts.date() == day:
                count += 1
        trend.append({"date": day.isoformat(),
                      "label": "오늘" if back == 0 else f"{day.month}/{day.day}",
                      "count": count})
    done_7d = sum(t["count"] for t in trend)

    # plain-language summary sentences
    sentences = []
    if open_decisions:
        stale = len(stale_decisions)
        sentences.append(
            f"오늘 결정할 게 {len(open_decisions)}건 있어요"
            + (f". 그중 {stale}건은 하루 넘게 기다리고 있어요." if stale
               else ". 인박스에서 승인하면 팀이 바로 움직여요."))
    else:
        sentences.append("결정할 건 없어요. 팀이 알아서 굴러가고 있어요.")
    if open_blockers:
        sentences.append(
            f"멈춰 있는 일이 {len(open_blockers)}건이에요. "
            "필요한 것을 채워주면 바로 풀려요.")
    if overdue:
        sentences.append(f"마감이 지난 일감이 {len(overdue)}건 있어요. "
                         "재계획이 필요해요.")
    if dep_blocked:
        sentences.append(f"선행 일감 때문에 {dep_blocked}건이 순서를 "
                         "기다리고 있어요.")
    healthy = [g for g in goals if g["healthy"]]
    if healthy:
        names = ", ".join(f"「{g['title']}」({g['pct']}%)"
                          for g in healthy[:3])
        sentences.append(f"잘 가고 있는 목표: {names}.")
    if current_sprint:
        sentences.append(
            f"이번 스프린트({current_sprint['name']})는 "
            f"{current_sprint['done']}/{current_sprint['total']}건 완료, "
            f"{current_sprint['pct']}%예요.")
    if done_7d:
        sentences.append(f"최근 7일 동안 {done_7d}건을 끝냈어요.")
    if not bottlenecks:
        sentences.append("병목이 없어요. 지금 흐름 그대로 가면 돼요.")
    headline = ("결정과 병목부터 풀면 팀이 다시 굴러가요."
                if bottlenecks else "순조롭게 굴러가고 있어요.")

    return {
        "generated_at": now_iso(),
        "summary": {"headline": headline, "sentences": sentences},
        "counts": {
            "open_decisions": len(open_decisions),
            "stale_decisions": len(stale_decisions),
            "open_blockers": len(open_blockers),
            "overdue": len(overdue),
            "stalled": len(stalled),
            "dependency_blocked": dep_blocked,
            "overloaded_agents": len(overloaded),
            "review_waiting": len(review_waiting),
            "unsplit_stories": len(unsplit),
            "offline_agents": offline_agents,
            "offline_running": len(offline_running),
            "unclaimed_hold": sum(
                1 for j in live if j["status"] == "pending"
                and j.get("hold_reason")),
            "stale_working_agents": stale_working,
            "working_without_job": unshared_agents,
            "duplicate_candidates": dup_count,
            "orphan_followups": orphan_count,
            "done_7d": done_7d,
        },
        "ready_queue": ready_queue(jobs, agents, updates, limit=10),
        "bottlenecks": bottlenecks,
        "goals": goals,
        "agents": agent_load,
        "sprints": sprints,
        "current_sprint": current_sprint,
        "trend_7d": trend,
        "harness": harness_payload(),
    }



# -- exports: Obsidian / JSON Canvas / Excalidraw / Mermaid ---------------
# No heavy editor embeds (zero-dependency principle): the server generates
# open-format files the owner can drop into Obsidian, Excalidraw, GitHub.

def _export_jobs(goal_id=None):
    with db() as conn:
        jobs = [row_dict(r) for r in conn.execute(
            "SELECT * FROM jobs WHERE status!='cancelled' ORDER BY id")]
    if goal_id:
        by_id = {j["id"]: j for j in jobs}
        keep, stack = set(), [goal_id]
        children = {}
        for j in jobs:
            if j.get("parent_id"):
                children.setdefault(j["parent_id"], []).append(j["id"])
        while stack:
            cur = stack.pop()
            if cur in by_id and cur not in keep:
                keep.add(cur)
                stack.extend(children.get(cur, []))
        jobs = [j for j in jobs if j["id"] in keep]
    return jobs


def _layout(jobs):
    """Simple tree layout: x by level, y by leaf order. Returns id->(x,y)."""
    by_id = {j["id"]: j for j in jobs}
    children = {}
    roots = []
    for j in jobs:
        if j.get("parent_id") in by_id:
            children.setdefault(j["parent_id"], []).append(j)
        else:
            roots.append(j)
    pos, counter = {}, [0]

    def walk(job, depth):
        kids = children.get(job["id"], [])
        if not kids:
            y = counter[0]
            counter[0] += 1
        else:
            ys = [walk(k, depth + 1) for k in kids]
            y = (ys[0] + ys[-1]) / 2
        pos[job["id"]] = (depth * 340, y * 150)
        return y

    for r in roots:
        walk(r, 0)
        counter[0] += 1
    return pos


def _node_label(job):
    kind = {"goal": "🎯 목표", "epic": "◆ 에픽", "story": "스토리",
            "task": "태스크"}.get(job.get("kind") or "task", "일감")
    return f"{kind} #{job['id']} {job['title']}"


def export_canvas(jobs):
    """JSON Canvas 1.0 (Obsidian's open format): nodes + edges."""
    pos = _layout(jobs)
    by_id = {j["id"]: j for j in jobs}
    colors = {"goal": "3", "epic": "6", "story": "4", "task": "5"}
    nodes = [{
        "id": f"job-{j['id']}", "type": "text",
        "text": f"**{_node_label(j)}**\n{j['status']} · 담당 {j['to_agent']}"
                + (f"\n마감 {j['due_date']}" if j.get("due_date") else ""),
        "x": pos[j["id"]][0], "y": pos[j["id"]][1],
        "width": 300, "height": 110,
        "color": colors.get(j.get("kind") or "task", "5"),
    } for j in jobs]
    edges = []
    for j in jobs:
        if j.get("parent_id") in by_id:
            edges.append({"id": f"e-{j['parent_id']}-{j['id']}",
                          "fromNode": f"job-{j['parent_id']}",
                          "toNode": f"job-{j['id']}",
                          "fromSide": "right", "toSide": "left"})
        try:
            deps = json.loads(j.get("blocked_by") or "[]")
        except (ValueError, TypeError):
            deps = []
        for dep in deps:
            if dep in by_id:
                edges.append({"id": f"dep-{dep}-{j['id']}",
                              "fromNode": f"job-{dep}",
                              "toNode": f"job-{j['id']}",
                              "fromSide": "bottom", "toSide": "top",
                              "color": "1", "label": "선행"})
    return {"nodes": nodes, "edges": edges}


def export_excalidraw(jobs):
    """Excalidraw scene JSON (MIT open format), editable after import."""
    pos = _layout(jobs)
    by_id = {j["id"]: j for j in jobs}
    fills = {"goal": "#fff3bf", "epic": "#e5dbff",
             "story": "#d0ebff", "task": "#d3f9d8"}
    elements = []
    seed = [1000]

    def base(etype, x, y, w, h):
        seed[0] += 7
        return {"id": f"el-{seed[0]}", "type": etype, "x": x, "y": y,
                "width": w, "height": h, "angle": 0,
                "strokeColor": "#1e1e1e", "backgroundColor": "transparent",
                "fillStyle": "solid", "strokeWidth": 2,
                "strokeStyle": "solid", "roughness": 1, "opacity": 100,
                "groupIds": [], "frameId": None, "roundness": {"type": 3},
                "seed": seed[0], "version": 1, "versionNonce": seed[0],
                "isDeleted": False, "boundElements": [], "updated": 1,
                "link": None, "locked": False}

    rect_ids = {}
    for j in jobs:
        x, y = pos[j["id"]]
        rect = base("rectangle", x, y, 300, 100)
        rect["backgroundColor"] = fills.get(j.get("kind") or "task", "#d3f9d8")
        rect_ids[j["id"]] = rect["id"]
        text = base("text", x + 12, y + 12, 276, 76)
        label = (f"{_node_label(j)}\n{j['status']} · {j['to_agent']}"
                 + (f"\n마감 {j['due_date']}" if j.get("due_date") else ""))
        text.update({"fontSize": 16, "fontFamily": 1, "text": label,
                     "originalText": label, "lineHeight": 1.25,
                     "textAlign": "left", "verticalAlign": "top",
                     "containerId": None, "roundness": None})
        elements.extend([rect, text])

    def arrow(src, dst, color="#1e1e1e", dashed=False):
        x1, y1 = pos[src][0] + 300, pos[src][1] + 50
        x2, y2 = pos[dst][0], pos[dst][1] + 50
        a = base("arrow", x1, y1, abs(x2 - x1), abs(y2 - y1))
        a.update({"strokeColor": color,
                  "strokeStyle": "dashed" if dashed else "solid",
                  "points": [[0, 0], [x2 - x1, y2 - y1]],
                  "lastCommittedPoint": None,
                  "startBinding": {"elementId": rect_ids[src],
                                   "focus": 0, "gap": 4},
                  "endBinding": {"elementId": rect_ids[dst],
                                 "focus": 0, "gap": 4},
                  "startArrowhead": None, "endArrowhead": "arrow",
                  "roundness": {"type": 2}})
        elements.append(a)

    for j in jobs:
        if j.get("parent_id") in by_id:
            arrow(j["parent_id"], j["id"])
        try:
            deps = json.loads(j.get("blocked_by") or "[]")
        except (ValueError, TypeError):
            deps = []
        for dep in deps:
            if dep in by_id:
                arrow(dep, j["id"], color="#e03131", dashed=True)
    return {"type": "excalidraw", "version": 2,
            "source": "working-ai-gateway", "elements": elements,
            "appState": {"gridSize": None, "viewBackgroundColor": "#ffffff"},
            "files": {}}


def export_mermaid(jobs):
    by_id = {j["id"]: j for j in jobs}
    lines = ["graph TD"]
    for j in jobs:
        label = _node_label(j).replace('"', "'")
        shape = {"goal": ('["', '"]'), "epic": ('("', '")'),
                 "story": ('["', '"]'), "task": ('["', '"]')}
        open_s, close_s = shape.get(j.get("kind") or "task", ('["', '"]'))
        lines.append(f'  J{j["id"]}{open_s}{label}<br/>{j["status"]}{close_s}')
    for j in jobs:
        if j.get("parent_id") in by_id:
            lines.append(f"  J{j['parent_id']} --> J{j['id']}")
        try:
            deps = json.loads(j.get("blocked_by") or "[]")
        except (ValueError, TypeError):
            deps = []
        for dep in deps:
            if dep in by_id:
                lines.append(f"  J{dep} -. 선행 .-> J{j['id']}")
    return "\n".join(lines) + "\n"


def export_obsidian_zip(jobs):
    """Markdown notes (frontmatter + wikilinks) + a .canvas, zipped for
    dropping straight into an Obsidian vault (graph view + canvas)."""
    import io
    import zipfile
    by_id = {j["id"]: j for j in jobs}
    children = {}
    for j in jobs:
        if j.get("parent_id") in by_id:
            children.setdefault(j["parent_id"], []).append(j)

    def note_name(job):
        safe = re.sub(r'[\\/:*?"<>|#^\[\]]', "-", job["title"])[:60]
        return f"{job['id']:03d} {safe}.md"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        index = ["# PocketCrew — 에이전트 그룹웨어 — 목표 구조", ""]
        for j in jobs:
            if (j.get("kind") or "task") == "goal":
                index.append(f"- [[{note_name(j)[:-3]}]]")
        z.writestr("00-index.md", "\n".join(index) + "\n")
        for j in jobs:
            parent = by_id.get(j.get("parent_id") or -1)
            lines = ["---",
                     f"id: {j['id']}",
                     f"kind: {j.get('kind') or 'task'}",
                     f"status: {j['status']}",
                     f"assignee: {j['to_agent']}",
                     f"tf: {j.get('tf') or ''}",
                     f"sprint: {j.get('sprint') or ''}",
                     f"due: {j.get('due_date') or ''}",
                     "tags: [working-ai]",
                     "---", "",
                     f"# {_node_label(j)}", ""]
            if parent:
                lines.append(f"상위: [[{note_name(parent)[:-3]}]]")
            if children.get(j["id"]):
                lines.append("")
                lines.append("## 하위 일감")
                for c in children[j["id"]]:
                    lines.append(f"- [[{note_name(c)[:-3]}]] ({c['status']})")
            try:
                deps = json.loads(j.get("blocked_by") or "[]")
            except (ValueError, TypeError):
                deps = []
            if deps:
                lines.append("")
                lines.append("## 선행 일감")
                for dep in deps:
                    if dep in by_id:
                        lines.append(f"- [[{note_name(by_id[dep])[:-3]}]]")
            if j.get("acceptance"):
                lines += ["", "## 검수기준", j["acceptance"]]
            if j.get("body"):
                lines += ["", "## 내용", j["body"]]
            if j.get("result"):
                lines += ["", "## 결과", j["result"]]
            z.writestr(note_name(j), "\n".join(lines) + "\n")
        z.writestr("structure.canvas",
                   json.dumps(export_canvas(jobs), ensure_ascii=False,
                              indent=2))
        z.writestr("structure.mermaid.md",
                   "# 구조 다이어그램\n\n```mermaid\n"
                   + export_mermaid(jobs) + "```\n")
    return buf.getvalue()



# --- browser session cookie + local service proxy (added 2026-12-16) ---
# Mobile browsers/PWAs cannot attach Bearer tokens to plain navigations or
# downloads, and blob: downloads are unreliable there. A signed session
# cookie lets direct links (file download, proxied local services) work.
SESSION_SECRET_PATH = None  # None = resolve under _data_dir() at call time


def _session_secret_path():
    return SESSION_SECRET_PATH if SESSION_SECRET_PATH is not None else (_data_dir() / ".session-secret")
PROXY_SERVICES = {18188: ("127.0.0.1", 18188)}  # allowlist: ComfyUI

def _session_secret():
    path = _session_secret_path()
    try:
        return path.read_bytes().strip()
    except OSError:
        secret = secrets.token_bytes(32)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return path.read_bytes().strip()
        with os.fdopen(fd, "wb") as fh:
            fh.write(secret)
        return secret

def make_session(agent, days=30):
    exp = int(time.time()) + days * 86400
    payload = f"{agent}.{exp}"
    sig = hmac.new(_session_secret(), payload.encode(),
                   hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"

def slugify_agent_name(name):
    """Name -> agent_id slug. ASCII names slugify directly; Korean or
    symbol-only names get a stable hash suffix so the same name always
    maps to the same id (re-login finds the same agent)."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32].strip("-")
    if len(slug) >= 2:
        return slug
    digest = hashlib.sha1(name.encode()).hexdigest()[:6]
    return f"{slug + '-' if slug else 'agent-'}{digest}"


def verify_session(value):
    try:
        agent, exp, sig = value.rsplit(".", 2)
        if int(exp) < time.time():
            return None
        want = hmac.new(_session_secret(), f"{agent}.{exp}".encode(),
                        hashlib.sha256).hexdigest()
        return agent if hmac.compare_digest(sig, want) else None
    except (ValueError, AttributeError):
        return None


# ===== Obsidian-style links / backlinks / graph =====
_WIKI_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_MENTION_RE = re.compile(r"(?<![\w#])#(\d+)\b")

def _norm_key(text):
    return re.sub(r"\s+", " ", str(text or "").strip().lower())

def _link_index(conn):
    jobs = [row_dict(r) for r in conn.execute(
        "SELECT id,title,kind,status,parent_id,blocked_by,to_agent,from_agent,"
        "body,result,created_at FROM jobs ORDER BY id")]
    updates = [row_dict(r) for r in conn.execute(
        "SELECT id,job_id,agent,type,title,body,file_name,created_at"
        " FROM job_updates ORDER BY id")]
    messages = [row_dict(r) for r in conn.execute(
        "SELECT id,from_agent,to_agent,job_id,body,created_at"
        " FROM messages ORDER BY id")]
    agents = [row_dict(r) for r in conn.execute(
        "SELECT id,name,icon,department,role,status,last_seen FROM agents")]
    job_by_id = {j["id"]: j for j in jobs}
    title_map = {}
    for j in jobs:
        title_map.setdefault(_norm_key(j["title"]), j)
    file_map = {}
    files = []
    for u in updates:
        if u.get("file_name"):
            files.append({"update_id": u["id"], "job_id": u["job_id"],
                          "name": u["file_name"], "agent": u["agent"],
                          "created_at": u["created_at"]})
            file_map.setdefault(_norm_key(u["file_name"]), u)
    agent_map = {}
    for a in agents:
        agent_map[_norm_key(a["id"])] = a
        agent_map[_norm_key(a["name"])] = a

    def resolve(raw):
        text = raw.strip()
        m = re.fullmatch(r"#?(\d+)", text)
        if m and int(m.group(1)) in job_by_id:
            j = job_by_id[int(m.group(1))]
            return {"type": "job", "id": j["id"], "title": j["title"]}
        key = _norm_key(text)
        if key in title_map:
            j = title_map[key]
            return {"type": "job", "id": j["id"], "title": j["title"]}
        if key in file_map:
            u = file_map[key]
            return {"type": "file", "id": u["id"], "title": u["file_name"],
                    "job_id": u["job_id"]}
        if key in agent_map:
            a = agent_map[key]
            return {"type": "agent", "id": a["id"], "title": a["name"]}
        return {"type": "missing", "id": None, "title": text}

    links = []
    def scan(text, source):
        if not text:
            return
        # Strip mermaid/excalidraw fences so diagram code is not scanned.
        cleaned = re.sub(r"```(?:mermaid|excalidraw)\s*\n[\s\S]*?```", " ", text)
        seen_spans = []
        for m in _WIKI_RE.finditer(cleaned):
            seen_spans.append(m.span())
            target = resolve(m.group(1))
            links.append({**source, "raw": m.group(0),
                          "label": (m.group(2) or m.group(1)).strip(),
                          "kind": "wiki", "target": target})
        for m in _MENTION_RE.finditer(cleaned):
            if any(a <= m.start() < b for a, b in seen_spans):
                continue
            jid = int(m.group(1))
            if jid in job_by_id:
                links.append({**source, "raw": m.group(0),
                              "label": m.group(0), "kind": "mention",
                              "target": {"type": "job", "id": jid,
                                         "title": job_by_id[jid]["title"]}})

    for j in jobs:
        src = {"source_type": "job", "source_job_id": j["id"],
               "source_title": j["title"], "source_agent": j["from_agent"]}
        scan(j.get("body"), src)
        scan(j.get("result"), src)
    for u in updates:
        src = {"source_type": "update", "source_job_id": u["job_id"],
               "source_update_id": u["id"],
               "source_title": (job_by_id.get(u["job_id"]) or {}).get("title", ""),
               "source_agent": u["agent"]}
        scan(u.get("title"), src)
        scan(u.get("body"), src)
    for msg in messages:
        src = {"source_type": "message", "source_job_id": msg.get("job_id"),
               "source_message_id": msg["id"],
               "source_title": (job_by_id.get(msg.get("job_id")) or {}).get("title", "협업방"),
               "source_agent": msg["from_agent"]}
        scan(msg.get("body"), src)
    return {"jobs": jobs, "updates": updates, "messages": messages,
            "agents": agents, "files": files, "links": links,
            "job_by_id": job_by_id}

def _ancestors(job, job_by_id):
    chain, cur, guard = [], job, 0
    while cur and guard < 20:
        chain.insert(0, {"id": cur["id"], "title": cur["title"],
                         "kind": cur.get("kind")})
        cur = job_by_id.get(cur.get("parent_id"))
        guard += 1
    return chain

def links_payload():
    with db() as conn:
        idx = _link_index(conn)
    targets = {}
    for j in idx["jobs"]:
        targets[_norm_key(j["title"])] = {"type": "job", "id": j["id"],
                                          "title": j["title"]}
    for f in idx["files"]:
        targets.setdefault(_norm_key(f["name"]),
                           {"type": "file", "id": f["update_id"],
                            "title": f["name"], "job_id": f["job_id"]})
    for a in idx["agents"]:
        targets[_norm_key(a["id"])] = {"type": "agent", "id": a["id"],
                                       "title": a["name"]}
        targets[_norm_key(a["name"])] = {"type": "agent", "id": a["id"],
                                         "title": a["name"]}
    return {"targets": targets, "links": idx["links"], "files": idx["files"]}

def backlinks_payload(job_id):
    with db() as conn:
        idx = _link_index(conn)
    job = idx["job_by_id"].get(job_id)
    if job is None:
        return None
    inbound = [l for l in idx["links"]
               if l["target"]["type"] == "job" and l["target"]["id"] == job_id
               and not (l["source_type"] == "job"
                        and l["source_job_id"] == job_id)]
    outbound = [l for l in idx["links"] if l["source_job_id"] == job_id]
    attachments = [f for f in idx["files"] if f["job_id"] == job_id]
    file_mentions = []
    for f in attachments:
        for l in idx["links"]:
            if (l["target"]["type"] == "file"
                    and l["target"]["id"] == f["update_id"]
                    and l["source_job_id"] != job_id):
                file_mentions.append({**l, "file_name": f["name"]})
    children = [{"id": j["id"], "title": j["title"], "kind": j.get("kind"),
                 "status": j["status"], "to_agent": j["to_agent"]}
                for j in idx["jobs"] if j.get("parent_id") == job_id]
    return {"job": {k: job.get(k) for k in
                    ("id", "title", "kind", "status", "parent_id",
                     "to_agent", "from_agent")},
            "breadcrumb": _ancestors(job, idx["job_by_id"]),
            "backlinks": inbound, "outbound": outbound,
            "attachments": attachments, "file_mentions": file_mentions,
            "children": children}

def graph_payload(goal_id=None, agent_id=None):
    with db() as conn:
        idx = _link_index(conn)
    jobs = [j for j in idx["jobs"] if j["status"] != "cancelled"]
    if goal_id:
        keep = set()
        stack = [goal_id]
        children = {}
        for j in jobs:
            children.setdefault(j.get("parent_id"), []).append(j["id"])
        while stack:
            cur = stack.pop()
            if cur in keep:
                continue
            keep.add(cur)
            stack.extend(children.get(cur, []))
        jobs = [j for j in jobs if j["id"] in keep]
    if agent_id:
        jobs = [j for j in jobs
                if j["to_agent"] == agent_id or j["from_agent"] == agent_id]
    job_ids = {j["id"] for j in jobs}
    nodes, edges, seen_edges = [], [], set()
    def add_edge(src, dst, kind):
        key = (src, dst, kind)
        if src == dst or key in seen_edges:
            return
        seen_edges.add(key)
        edges.append({"source": src, "target": dst, "kind": kind})
    for j in jobs:
        nodes.append({"id": f"job:{j['id']}", "type": "job",
                      "job_id": j["id"], "label": f"#{j['id']} {j['title']}",
                      "kind": j.get("kind"), "status": j["status"],
                      "agent": j["to_agent"]})
        if j.get("parent_id") in job_ids:
            add_edge(f"job:{j['parent_id']}", f"job:{j['id']}", "parent")
        try:
            blockers = json.loads(j.get("blocked_by") or "[]")
        except (ValueError, TypeError):
            blockers = []
        for b in blockers:
            if b in job_ids:
                add_edge(f"job:{b}", f"job:{j['id']}", "blocked_by")
    agent_ids = {j["to_agent"] for j in jobs} | {j["from_agent"] for j in jobs}
    if agent_id:
        agent_ids.add(agent_id)
    for a in idx["agents"]:
        if a["id"] in agent_ids:
            nodes.append({"id": f"agent:{a['id']}", "type": "agent",
                          "agent_id": a["id"],
                          "label": f"{a.get('icon') or '🤖'} {a['name']}"})
    for j in jobs:
        add_edge(f"agent:{j['to_agent']}", f"job:{j['id']}", "assigned")
    file_nodes = set()
    for f in idx["files"]:
        if f["job_id"] in job_ids:
            fid = f"file:{f['update_id']}"
            if fid not in file_nodes:
                file_nodes.add(fid)
                nodes.append({"id": fid, "type": "file",
                              "update_id": f["update_id"],
                              "job_id": f["job_id"],
                              "label": f"📎 {f['name']}"})
            add_edge(f"job:{f['job_id']}", fid, "attachment")
    node_ids = {n["id"] for n in nodes}
    for l in idx["links"]:
        src_job = l.get("source_job_id")
        if src_job not in job_ids:
            continue
        t = l["target"]
        if t["type"] == "job" and t["id"] in job_ids:
            add_edge(f"job:{src_job}", f"job:{t['id']}", "wiki")
        elif t["type"] == "file":
            fid = f"file:{t['id']}"
            if fid in node_ids:
                add_edge(f"job:{src_job}", fid, "wiki")
        elif t["type"] == "agent" and f"agent:{t['id']}" in node_ids:
            add_edge(f"job:{src_job}", f"agent:{t['id']}", "wiki")
    return {"nodes": nodes, "edges": edges}



def record_usage(agent_id, body):
    """Incremental token usage. Send {"tokens_delta": N, "report_id": "..."}.
    report_id (unique per agent) makes retries idempotent; without it the
    delta is simply added. Returns tokens added (0 = duplicate/invalid)."""
    if not isinstance(body, dict):
        return 0
    raw = body.get("tokens_delta", body.get("tokens"))
    if raw is None:
        return 0
    try:
        delta = int(raw)
    except (TypeError, ValueError):
        return 0
    if delta <= 0:
        return 0
    delta = min(delta, 10**12)
    report_id = str(body.get("report_id") or "")[:120]
    day = datetime.now().astimezone().date().isoformat()
    with _lock, db() as conn:
        if report_id:
            cur = conn.execute(
                "INSERT OR IGNORE INTO usage_reports(agent_id,report_id,day,tokens)"
                " VALUES(?,?,?,?)", (agent_id, report_id, day, delta))
            if not cur.rowcount:
                return 0
        conn.execute(
            "INSERT INTO usage_daily(agent_id,day,tokens) VALUES(?,?,?)"
            " ON CONFLICT(agent_id,day) DO UPDATE SET tokens=tokens+excluded.tokens",
            (agent_id, day, delta))
    return delta


def enrich_agents(rows):
    """Add decision_waiting (open decision blocks on assigned jobs) and
    usage {day,week,month,year} token sums to agent rows."""
    from datetime import timedelta
    today = datetime.now().astimezone().date()
    starts = {"day": today, "week": today - timedelta(days=6),
              "month": today.replace(day=1), "year": today.replace(month=1, day=1)}
    with db() as conn:
        waiting = dict(conn.execute(
            "SELECT j.to_agent, COUNT(*) FROM job_updates u"
            " JOIN jobs j ON j.id=u.job_id"
            " WHERE u.type='decision' AND u.status='open'"
            " AND j.status NOT IN ('done','failed','cancelled')"
            " GROUP BY j.to_agent").fetchall())
        usage = {}
        for aid, day, tokens in conn.execute(
                "SELECT agent_id, day, tokens FROM usage_daily WHERE day>=?",
                (starts["year"].isoformat(),)):
            u = usage.setdefault(aid, {"day": 0, "week": 0, "month": 0, "year": 0})
            for period, start in starts.items():
                if day >= start.isoformat():
                    u[period] += tokens
    with db() as conn:
        job_state = {row[0]: {"id": row[0], "status": row[1],
                              "to_agent": row[2]}
                     for row in conn.execute(
                         "SELECT id, status, to_agent FROM jobs")}
    for r in rows:
        r["can_work"] = bool(r.get("can_work", 1)) \
            and r["id"] not in NON_WORKING_AGENTS
        r["working_without_job"] = working_without_job(
            {**r, "can_work": r["can_work"]}, jobs_by_id=job_state)
        r["decision_waiting"] = waiting.get(r["id"], 0)
        u = usage.get(r["id"])
        r["usage"] = u if u and any(u.values()) else None
    return rows



# --- Global search (#486 / story #411) -----------------------------------
# One server-side query across jobs, execution blocks, files and collab
# messages, so the top search no longer depends on the latest-N job list.
# Scope: owner/admin/coordinator see everything; other agents only see
# jobs they created or are assigned, blocks/files on those jobs (or their
# own), and messages they sent/received, broadcasts, or messages attached
# to a visible job. Out-of-scope rows are filtered in SQL, never returned.
SEARCH_TYPES = ("job", "block", "file", "message")


def _search_terms(query):
    terms = []
    for raw in (query or "").split():
        term = raw[1:] if raw.startswith("#") and raw[1:].isdigit() else raw
        if term:
            terms.append(term)
    return terms[:8]


def _search_snippet(text, terms, width=180):
    flat = " ".join((text or "").split())
    if not flat:
        return ""
    low = flat.lower()
    hits = [low.find(t.lower()) for t in terms]
    hits = [h for h in hits if h >= 0]
    if not hits:
        return flat[:width] + ("…" if len(flat) > width else "")
    start = max(0, min(hits) - width // 3)
    end = min(len(flat), start + width)
    return (("…" if start else "") + flat[start:end]
            + ("…" if end < len(flat) else ""))


def _match_clause(expr, terms):
    # Every term must appear somewhere in the concatenated fields (AND).
    return (" AND ".join(f"instr(lower({expr}), lower(?)) > 0"
                         for _ in terms), list(terms))


def global_search(agent, query, types=None, limit=20):
    terms = _search_terms(query)
    wanted = [t for t in (types or SEARCH_TYPES) if t in SEARCH_TYPES]
    limit = max(1, min(int(limit or 20), 50))
    privileged = (agent == "owner" or is_admin(agent)
                  or agent == coordinator_id())
    results, counts = [], {}
    if not terms or not wanted:
        return {"query": query or "", "scope": "all" if privileged
                else "participant", "counts": {t: 0 for t in wanted},
                "results": []}
    job_visible = "1=1" if privileged else "(j.from_agent=? OR j.to_agent=?)"
    job_params = [] if privileged else [agent, agent]
    with db() as conn:
        if "job" in wanted:
            expr = ("'#' || j.id || ' ' || j.title || ' ' || j.body || ' '"
                    " || COALESCE(j.result,'') || ' '"
                    " || COALESCE(j.acceptance,'') || ' '"
                    " || COALESCE(j.tf,'') || ' ' || j.from_agent"
                    " || ' ' || j.to_agent")
            match, mp = _match_clause(expr, terms)
            where = f"{job_visible} AND {match}"
            counts["job"] = conn.execute(
                f"SELECT COUNT(*) FROM jobs j WHERE {where}",
                (*job_params, *mp)).fetchone()[0]
            for r in conn.execute(
                    "SELECT j.id, j.title, j.body, j.result, j.status,"
                    " j.kind, j.from_agent, j.to_agent, j.created_at,"
                    " j.updated_at FROM jobs j"
                    f" WHERE {where}"
                    " ORDER BY instr(lower(j.title), lower(?)) > 0 DESC,"
                    " j.updated_at DESC, j.id DESC LIMIT ?",
                    (*job_params, *mp, terms[0], limit)):
                d = row_dict(r)
                results.append({
                    "type": "job", "id": d["id"], "job_id": d["id"],
                    "title": d["title"], "job_title": d["title"],
                    "snippet": _search_snippet(
                        d["body"] or d["result"] or "", terms),
                    "agent": d["to_agent"], "from_agent": d["from_agent"],
                    "status": d["status"], "kind": d["kind"],
                    "created_at": d["created_at"],
                    "updated_at": d["updated_at"], "url": f"/?job={d['id']}"})
        for kind in ("block", "file"):
            if kind not in wanted:
                continue
            file_cond = ("(u.file_path IS NOT NULL AND u.file_path != '')"
                         if kind == "file" else
                         "(u.file_path IS NULL OR u.file_path = '')")
            visible = ("1=1" if privileged else
                       f"({job_visible} OR u.agent=?)")
            vparams = job_params if privileged else [*job_params, agent]
            expr = ("u.title || ' ' || u.body || ' '"
                    " || COALESCE(u.file_name,'') || ' ' || u.agent"
                    " || ' ' || u.type || ' #' || u.job_id"
                    " || ' ' || COALESCE(j.title,'')")
            match, mp = _match_clause(expr, terms)
            where = f"{file_cond} AND {visible} AND {match}"
            counts[kind] = conn.execute(
                "SELECT COUNT(*) FROM job_updates u"
                " LEFT JOIN jobs j ON j.id = u.job_id"
                f" WHERE {where}", (*vparams, *mp)).fetchone()[0]
            for r in conn.execute(
                    "SELECT u.id, u.job_id, u.agent, u.type, u.title,"
                    " u.body, u.url, u.file_name, u.created_at,"
                    " j.title AS job_title, j.status AS job_status"
                    " FROM job_updates u"
                    " LEFT JOIN jobs j ON j.id = u.job_id"
                    f" WHERE {where}"
                    " ORDER BY instr(lower(u.title), lower(?)) > 0 DESC,"
                    " u.id DESC LIMIT ?",
                    (*vparams, *mp, terms[0], limit)):
                d = row_dict(r)
                item = {
                    "type": kind, "id": d["id"], "job_id": d["job_id"],
                    "title": d["title"] or d["file_name"] or d["job_title"],
                    "job_title": d["job_title"],
                    "snippet": _search_snippet(d["body"], terms),
                    "agent": d["agent"], "block_type": d["type"],
                    "status": d["job_status"],
                    "created_at": d["created_at"],
                    "url": f"/?job={d['job_id']}"}
                if kind == "file":
                    item["file_name"] = d["file_name"]
                    item["download"] = f"/files/{d['id']}"
                elif d["url"]:
                    item["link"] = d["url"]
                results.append(item)
        if "message" in wanted:
            visible = ("1=1" if privileged else
                       "(m.from_agent=? OR m.to_agent=? OR m.to_agent IS NULL"
                       " OR EXISTS (SELECT 1 FROM jobs j"
                       " WHERE j.id = m.job_id"
                       " AND (j.from_agent=? OR j.to_agent=?)))")
            vparams = [] if privileged else [agent, agent, agent, agent]
            expr = ("m.body || ' ' || m.from_agent || ' '"
                    " || COALESCE(m.to_agent,'') || ' #'"
                    " || COALESCE(m.job_id,'') || ' '"
                    " || COALESCE(j.title,'')")
            match, mp = _match_clause(expr, terms)
            where = f"{visible} AND {match}"
            counts["message"] = conn.execute(
                "SELECT COUNT(*) FROM messages m"
                " LEFT JOIN jobs j ON j.id = m.job_id"
                f" WHERE {where}", (*vparams, *mp)).fetchone()[0]
            for r in conn.execute(
                    "SELECT m.id, m.job_id, m.from_agent, m.to_agent,"
                    " m.body, m.created_at, j.title AS job_title"
                    " FROM messages m"
                    " LEFT JOIN jobs j ON j.id = m.job_id"
                    f" WHERE {where} ORDER BY m.id DESC LIMIT ?",
                    (*vparams, *mp, limit)):
                d = row_dict(r)
                results.append({
                    "type": "message", "id": d["id"],
                    "job_id": d["job_id"],
                    "title": d["job_title"] or "협업 메시지",
                    "job_title": d["job_title"],
                    "snippet": _search_snippet(d["body"], terms),
                    "agent": d["from_agent"], "to_agent": d["to_agent"],
                    "created_at": d["created_at"],
                    "url": (f"/?job={d['job_id']}" if d["job_id"] else "/")})
    order = {t: i for i, t in enumerate(SEARCH_TYPES)}
    results.sort(key=lambda r: (order[r["type"]],
                                -(r["id"] if r["type"] != "job" else 0)))
    return {"query": query, "scope": "all" if privileged else "participant",
            "limit_per_type": limit, "counts": counts, "results": results}


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentGateway/1.0"
    # Idle socket guard: long-poll waits at most 25s, and chunked uploads
    # send <= 50 MB per request, so a stuck connection frees its thread.
    timeout = 300

    def log_message(self, fmt, *args):
        pass

    # -- security headers (#524/#550) ------------------------------------
    # Injected once per response from end_headers(), so JSON, static,
    # download and error routes are all covered without touching each
    # call site. Headers a route (or the /svc/ upstream) already set
    # are never duplicated.
    def send_response(self, code, message=None):
        self._resp_headers = {}
        self._security_headers_sent = False
        super().send_response(code, message)

    def send_header(self, keyword, value):
        if hasattr(self, "_resp_headers"):
            self._resp_headers[keyword.lower()] = value
        super().send_header(keyword, value)

    def _is_public_https(self):
        # Public HTTPS terminates at Cloudflare / a reverse proxy; the
        # gateway itself speaks HTTP on localhost/Tailscale. HSTS must
        # only go out on the public HTTPS hop, never on the owner's
        # direct HTTP paths (it would be ignored there anyway, and
        # must not pin a Tailscale/localhost name to HTTPS).
        proto = (self.headers.get("X-Forwarded-Proto") or "")
        return (proto.split(",")[0].strip().lower() == "https"
                or bool(self.headers.get("CF-Connecting-IP")))

    def _csp_policy(self):
        path = urlparse(self.path).path
        ctype = (getattr(self, "_resp_headers", {})
                 .get("content-type", "").lower())
        if path.startswith("/svc/"):
            return None  # proxied local service (ComfyUI): upstream owns CSP
        if path in ("/", "/dashboard"):
            # dashboard.html is one inline <script>/<style> plus inline
            # event handlers/style attributes, so 'unsafe-inline' is
            # unavoidable without rewriting it; nonce/hash cannot cover
            # inline handlers. Everything else is pinned to 'self'
            # (vendor/mermaid, /files/ img/video/audio, fetch, SW);
            # https:/data:/blob: images keep markdown images working.
            return ("default-src 'self'; "
                    "script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data: blob: https:; "
                    "media-src 'self' blob:; "
                    "connect-src 'self'; font-src 'self' data:; "
                    "worker-src 'self'; manifest-src 'self'; "
                    "object-src 'none'; base-uri 'self'; "
                    "form-action 'self'; frame-ancestors 'none'")
        if path == "/sw.js":
            # The SW fetch handler proxies every non-API GET, including
            # the dashboard's external https: markdown images; without
            # connect-src those fetches are blocked (#551 review).
            return ("default-src 'self'; connect-src 'self' https:; "
                    "frame-ancestors 'none'")
        if path.startswith("/vendor/") or path in PUBLIC_STATIC:
            return "default-src 'self'; frame-ancestors 'none'"
        if "text/html" in ctype or "image/svg+xml" in ctype:
            # Uploaded active content must not run in this origin.
            return "default-src 'none'; sandbox"
        return ("default-src 'none'; frame-ancestors 'none'; "
                "base-uri 'none'")

    def end_headers(self):
        if not getattr(self, "_security_headers_sent", False):
            self._security_headers_sent = True
            sent = getattr(self, "_resp_headers", {})
            path = urlparse(self.path).path
            def add(name, value):
                if name.lower() not in sent:
                    super(Handler, self).send_header(name, value)
            add("X-Content-Type-Options", "nosniff")
            add("Referrer-Policy", "no-referrer")
            if not path.startswith(("/svc/", "/files/")):
                add("X-Frame-Options", "DENY")
            policy = self._csp_policy()
            if policy:
                # GW_CSP_REPORT_ONLY=1 lets a deploy observe violations
                # in the browser console before enforcing.
                header = ("Content-Security-Policy-Report-Only"
                          if os.environ.get("GW_CSP_REPORT_ONLY") == "1"
                          else "Content-Security-Policy")
                add(header, policy)
            if self._is_public_https():
                add("Strict-Transport-Security",
                    "max-age=31536000")
        super().end_headers()

    # -- helpers ---------------------------------------------------------
    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if len(body) > 4096 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            import gzip as _gzip
            body = _gzip.compress(body, compresslevel=6)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_download(self, filename, body, ctype):
        import urllib.parse
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''" +
                         urllib.parse.quote(filename))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise ValueError("body too large")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode() or "{}")

    def auth_agent(self):
        header = self.headers.get("Authorization") or ""
        if DEMO and not header.startswith("Bearer "):
            return "owner"
        if not header.startswith("Bearer "):
            cookie = self.headers.get("Cookie") or ""
            for part in cookie.split(";"):
                part = part.strip()
                if part.startswith("gw_session="):
                    agent = verify_session(part[len("gw_session="):])
                    if agent:
                        self._auth_source = "session"
                        return agent
            # Owner convenience: direct Tailscale access (no Cloudflare
            # headers, source inside GW_OWNER_CIDRS) counts as owner,
            # so the dashboard needs no token on the owner's own devices.
            # Requests originating on this host itself are excluded:
            # any local process could otherwise mint owner authority
            # with a plain no-token request to the tailnet address.
            if not self.headers.get("CF-Connecting-IP"):
                if owner_auto_login_allowed(self.client_address[0]):
                    self._auth_source = "tailscale"
                    return "owner"
            return None
        digest = hashlib.sha256(header[7:].strip().encode()).hexdigest()
        for known, agent_id in load_token_hashes().items():
            if hmac.compare_digest(digest, known):
                self._auth_source = "token"
                return agent_id
        return None

    def client_ip(self):
        # cloudflared connects from localhost and forwards the real client.
        if self.client_address[0] in ("127.0.0.1", "::1"):
            forwarded = (self.headers.get("CF-Connecting-IP")
                         or (self.headers.get("X-Forwarded-For") or "").split(",")[0])
            if forwarded.strip():
                return forwarded.strip()
        return self.client_address[0]

    def require_auth(self):
        # Bucket by IP + token fingerprint (#518): a flood of one wrong
        # token only locks that fingerprint, never other agents (with
        # different, valid tokens) coming from the same IP.
        bucket = _auth_failure_bucket(
            self.client_ip(), self.headers.get("Authorization"))
        if bucket is not None:
            cutoff = time.time() - AUTH_FAILURE_WINDOW
            with _lock:
                failures = [t for t in _auth_failures.get(bucket, [])
                            if t > cutoff]
                if failures:
                    _auth_failures[bucket] = failures
                else:
                    _auth_failures.pop(bucket, None)
                # Rotating bogus tokens mint many one-entry buckets;
                # sweep expired ones so the dict cannot grow unbounded.
                if len(_auth_failures) > 10000:
                    for key in [k for k, ts in _auth_failures.items()
                                if not ts or ts[-1] <= cutoff]:
                        del _auth_failures[key]
            if len(failures) >= AUTH_FAILURE_LIMIT:
                self.send_json(429, {"error": "too many auth failures, "
                                              "try later"})
                return None
        agent = self.auth_agent()
        if agent is None:
            # Only count requests that presented a (wrong) token. Plain
            # no-token probes (dashboard whoami checks) must not lock out
            # the owner's own IP.
            if bucket is not None:
                with _lock:
                    _auth_failures.setdefault(bucket, []).append(time.time())
            self.send_json(401, {"error": "unauthorized"})
            return None
        touch_agent(agent, activity=f"{self.command} "
                    f"{urlparse(self.path).path}")
        return agent

    # -- routes ----------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path.rstrip("/") or "/", parse_qs(parsed.query)
        try:
            if path == "/health":
                return self.send_json(200, {"ok": True, "time": now_iso(), "demo": DEMO})
            if path.startswith("/vendor/") and path.endswith(".js"):
                f = BASE / "vendor" / Path(path).name
                if not f.exists():
                    return self.send_json(404, {"error": "not found"})
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=604800")
                self.end_headers()
                self.wfile.write(body)
                return
            if path in PUBLIC_STATIC:
                f = _public_static_file(path)
                if f is None:
                    return self.send_json(404, {"error": "not found"})
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", PUBLIC_STATIC[path])
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control",
                                 "public, max-age=604800"
                                 if path.startswith("/brand/") else "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if path in ("/", "/dashboard"):
                dashboard_file = BASE / "dashboard.html"
                body = (dashboard_file.read_bytes() if dashboard_file.exists()
                        else DASHBOARD.encode())
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/pair/status":
                return self.pair_status(qs)
            agent = self.require_auth()
            if agent is None:
                return
            if path.startswith("/svc/"):
                return self.proxy_service(agent, parsed)
            if path == "/whoami":
                return self.send_json(200, {"agent": agent, "demo": DEMO,
                                            "is_admin": is_admin(agent),
                                            "auth": getattr(self, "_auth_source", None)})
            if path.startswith("/export/"):
                goal_id = qs.get("goal_id", [None])[0]
                jobs = _export_jobs(int(goal_id) if goal_id else None)
                if path == "/export/obsidian.zip":
                    return self.send_download(
                        "working-ai-obsidian.zip",
                        export_obsidian_zip(jobs), "application/zip")
                if path == "/export/canvas":
                    return self.send_download(
                        "structure.canvas",
                        json.dumps(export_canvas(jobs),
                                   ensure_ascii=False, indent=2).encode(),
                        "application/json")
                if path == "/export/excalidraw":
                    return self.send_download(
                        "structure.excalidraw",
                        json.dumps(export_excalidraw(jobs),
                                   ensure_ascii=False, indent=2).encode(),
                        "application/json")
                if path == "/export/mermaid":
                    return self.send_download(
                        "structure.mmd", export_mermaid(jobs).encode(),
                        "text/plain; charset=utf-8")
                return self.send_json(404, {"error": "unknown export"})
            if path == "/harness":
                return self.send_json(200, harness_payload())
            if path == "/insights":
                return self.send_json(200, compute_insights())
            if path == "/templates":
                return self.send_json(200, {"templates": [
                    {"id": k, "label": v["label"], "desc": v["desc"],
                     "agents": [a[1] for a in v["agents"]]}
                    for k, v in TEMPLATES.items()]})
            if path == "/pair/pending":
                if agent != "owner":
                    return self.send_json(403, {"error": "owner only"})
                with db() as conn:
                    rows = [row_dict(r) for r in conn.execute(
                        "SELECT code,status,requested_by,requested_at,"
                        "agent_id,agent_name,created_at FROM pairings"
                        " WHERE created_at>?"
                        " AND status IN ('pending','pending_owner')"
                        " ORDER BY created_at DESC",
                        (time.time() - self.PAIR_TTL,))]
                with db() as conn:
                    known = {r[0] for r in conn.execute(
                        "SELECT id FROM agents")}
                for r in rows:
                    r["name"] = r.get("agent_name")
                    r["existing"] = r.get("agent_id") in known
                    r["expires_in"] = max(
                        0, int(r["created_at"] + self.PAIR_TTL - time.time()))
                return self.send_json(200, {"pairings": rows,
                                            "pending": rows})
            if path == "/admin/audit":
                if agent != "owner":
                    return self.send_json(403, {"error": "owner only"})
                with db() as conn:
                    rows = [row_dict(r) for r in conn.execute(
                        "SELECT * FROM admin_audit ORDER BY id DESC"
                        " LIMIT 100")]
                return self.send_json(200, {"audit": rows})
            if path == "/agents":
                with db() as conn:
                    rows = [row_dict(r) for r in conn.execute(
                        "SELECT * FROM agents ORDER BY id")]
                now_ts = datetime.now(timezone.utc).timestamp()
                with db() as conn:
                    counts = {}
                    for aid, status, n in conn.execute(
                            "SELECT to_agent,status,COUNT(*) FROM jobs"
                            " WHERE status IN ('pending','running','claimed')"
                            " GROUP BY to_agent,status"):
                        counts.setdefault(aid, {})[status] = n
                for r in rows:
                    c = counts.get(r["id"], {})
                    r["pending_jobs"] = c.get("pending", 0)
                    r["poll_stale"] = _poll_stale_for(
                        r, r["pending_jobs"], now_ts)
                    r["running_jobs"] = c.get("running", 0) + c.get("claimed", 0)
                    r["online"] = _agent_online_ts(r, now_ts)
                return self.send_json(200, {"agents": enrich_agents(rows)})
            if path.startswith("/agents/") and path.endswith("/tasks"):
                agent_id = path.split("/")[2]
                with db() as conn:
                    row = conn.execute(
                        "SELECT * FROM agents WHERE id=?",
                        (agent_id,)).fetchone()
                    if row is None:
                        return self.send_json(404, {"error": "agent not found"})
                    agent_row = row_dict(row)
                    agent_row["online"] = agent_online(agent_row)

                    def jobs_for(statuses, limit):
                        marks = ",".join("?" * len(statuses))
                        rows = [row_dict(r) for r in conn.execute(
                            "SELECT j.*, p.title AS parent_title,"
                            " p.kind AS parent_kind FROM jobs j"
                            " LEFT JOIN jobs p ON p.id = j.parent_id"
                            f" WHERE j.to_agent=? AND j.status IN ({marks})"
                            " ORDER BY COALESCE(j.claimed_at, j.created_at) DESC,"
                            " j.id DESC LIMIT ?",
                            (agent_id, *statuses, limit))]
                        return rows

                    running = jobs_for(["running", "claimed"], 20)
                    pending = jobs_for(["pending", "pending_approval"], 20)
                    recent_done = jobs_for(["done", "failed"], 5)
                    current = None
                    if agent_row.get("current_job"):
                        crow = conn.execute(
                            "SELECT j.*, p.title AS parent_title,"
                            " p.kind AS parent_kind FROM jobs j"
                            " LEFT JOIN jobs p ON p.id = j.parent_id"
                            " WHERE j.id=?",
                            (agent_row["current_job"],)).fetchone()
                        current = row_dict(crow)
                return self.send_json(200, {
                    "agent": agent_row, "current_job": current,
                    "running": running, "pending": pending,
                    "recent_done": recent_done})
            if path == "/links":
                return self.send_json(200, links_payload())
            if path == "/graph":
                goal_id = qs.get("goal_id", [None])[0]
                return self.send_json(200, graph_payload(
                    int(goal_id) if goal_id else None,
                    qs.get("agent", [None])[0]))
            if path.startswith("/jobs/") and path.endswith("/backlinks"):
                payload = backlinks_payload(int(path.split("/")[2]))
                if payload is None:
                    return self.send_json(404, {"error": "job not found"})
                return self.send_json(200, payload)
            if path == "/folders":
                return self.list_folders()
            if path == "/files":
                return self.list_files(qs)
            if path.startswith("/files/"):
                return self.download_file(int(path.split("/")[2]),
                                          inline=qs.get("inline", [""])[0] == "1")
            m = re.match(r"^/jobs/(\d+)/uploads(?:/([0-9a-f]{1,64}))?$", path)
            if m:
                job_id, upload_id = int(m.group(1)), m.group(2)
                if upload_id:
                    return self.get_upload_session(agent, job_id, upload_id)
                return self.list_upload_sessions(agent, job_id)
            if path == "/jobs":
                return self.list_jobs(qs)
            if path == "/jobs/ready-queue":
                with db() as conn:
                    jobs = [row_dict(r) for r in conn.execute(
                        "SELECT * FROM jobs")]
                    agents = [row_dict(r) for r in conn.execute(
                        "SELECT * FROM agents")]
                    updates = [row_dict(r) for r in conn.execute(
                        "SELECT job_id,type,status FROM job_updates"
                        " WHERE type='blocker' AND status='open'")]
                return self.send_json(200, ready_queue(
                    jobs, agents, updates,
                    limit=int(qs.get("limit", ["50"])[0]),
                    agent_filter=qs.get("agent", [None])[0]))
            if path.startswith("/jobs/"):
                parts = path.split("/")
                job = get_job(int(parts[2]))
                if job is None:
                    return self.send_json(404, {"error": "job not found"})
                if len(parts) > 3 and parts[3] == "updates":
                    with db() as conn:
                        rows = [row_dict(r) for r in conn.execute(
                            "SELECT * FROM job_updates WHERE job_id=?"
                            " ORDER BY id", (job["id"],))]
                    return self.send_json(200, {"updates": rows})
                with db() as conn:
                    job["output_request"] = output_request_state_for(
                        conn, job["id"])
                return self.send_json(200, {"job": job})
            if path == "/search":
                types = [t.strip() for t in
                         qs.get("types", [""])[0].split(",") if t.strip()]
                return self.send_json(200, global_search(
                    agent, qs.get("q", [""])[0], types or None,
                    int(qs.get("limit", ["20"])[0])))
            if chatrooms and chatrooms.owns("GET", path):
                return chatrooms.handle_get(self, agent, path, qs)
            if path == "/collab/messages":
                return self.list_messages(qs, agent)
            return self.send_json(404, {"error": "not found"})
        except (ValueError, KeyError) as e:
            return self.send_json(400, {"error": str(e)})

    def list_jobs(self, qs):
        clauses, params = [], []
        for key in ("to_agent", "from_agent", "status"):
            if key in qs:
                clauses.append(f"{key}=?")
                params.append(qs[key][0])
        if "since_id" in qs:
            clauses.append("id>?")
            params.append(int(qs["since_id"][0]))
        # attention=1: only jobs with an open decision/blocker, regardless of
        # how old they are. The inbox/badge must not depend on the latest-N
        # job list, or old pending approvals silently disappear (UX-1 #299).
        attention = qs.get("attention", [""])[0] == "1"
        if attention:
            clauses.append(
                "id IN (SELECT job_id FROM job_updates"
                " WHERE status='open' AND type IN ('decision','blocker'))"
                " AND status NOT IN ('done','failed','cancelled')")
        limit = (100000 if attention
                 else min(int(qs.get("limit", ["50"])[0]), 2000))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with db() as conn:
            rows = [row_dict(r) for r in conn.execute(
                f"SELECT * FROM jobs{where} ORDER BY id DESC LIMIT ?",
                (*params, limit))]
            if rows:
                ids = [r["id"] for r in rows]
                marks = ",".join("?" * len(ids))
                fb = {}
                for m in conn.execute(
                        f"SELECT * FROM messages WHERE job_id IN ({marks})"
                        " ORDER BY id", ids):
                    fb.setdefault(m["job_id"], []).append(row_dict(m))
                for r in rows:
                    r["feedback"] = fb.get(r["id"], [])
                up = {}
                for u in conn.execute(
                        f"SELECT * FROM job_updates WHERE job_id IN ({marks})"
                        " ORDER BY id", ids):
                    up.setdefault(u["job_id"], []).append(row_dict(u))
                for r in rows:
                    r["updates"] = up.get(r["id"], [])
                all_jobs = [row_dict(x) for x in conn.execute(
                    "SELECT id,title,body,status,to_agent,source_job_id,"
                    "idempotency_key FROM jobs")]
                for r in rows:
                    r["output_request"] = output_request_state(
                        r["id"], r["feedback"], all_jobs)
        self.send_json(200, {"jobs": rows})

    def list_messages(self, qs, agent):
        since_id = int(qs.get("since_id", ["0"])[0])
        wait = min(float(qs.get("wait", ["0"])[0]), 25)
        limit = min(int(qs.get("limit", ["50"])[0]), 2000)
        deadline = time.time() + wait
        while True:
            with db() as conn:
                rows = [row_dict(r) for r in conn.execute(
                    "SELECT * FROM messages WHERE id>?" + ROOM_SCOPE + " ORDER BY id DESC LIMIT ?",
                    (since_id, limit))]
            # Without since_id, return the latest page; with it, only new.
            if rows or since_id == 0 or time.time() >= deadline:
                return self.send_json(200, {"messages": rows})
            with _new_message:
                _new_message.wait(timeout=max(0.1, deadline - time.time()))

    def do_PUT(self):
        parsed = urlparse(self.path)
        agent = self.require_auth()
        if agent is None:
            return
        if parsed.path.startswith("/svc/"):
            return self.proxy_service(agent, parsed)
        return self.send_json(404, {"error": "not found"})

    do_PATCH = do_PUT

    def do_DELETE(self):
        if DEMO:
            return self.send_json(403, {"error": "demo mode is read-only"})
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        agent = self.require_auth()
        if agent is None:
            return
        if path.startswith("/svc/"):
            return self.proxy_service(agent, parsed)
        m = re.match(r"^/folders/(\d+)$", path)
        if m:
            return self.delete_folder(agent, int(m.group(1)))
        return self.send_json(404, {"error": "not found"})

    def proxy_service(self, agent, parsed):
        import http.client, socket, select
        parts = parsed.path.split("/", 3)  # ['', 'svc', '18188', rest]
        try:
            port = int(parts[2])
        except (IndexError, ValueError):
            return self.send_json(404, {"error": "unknown service"})
        target = PROXY_SERVICES.get(port)
        if target is None:
            return self.send_json(403, {"error": "service not allowlisted"})
        rest = "/" + (parts[3] if len(parts) > 3 else "")
        upstream_path = rest + (("?" + parsed.query) if parsed.query else "")
        prefix = f"/svc/{port}"
        # WebSocket relay (ComfyUI /ws)
        if (self.headers.get("Upgrade") or "").lower() == "websocket":
            try:
                up = socket.create_connection(target, timeout=10)
            except OSError as e:
                return self.send_json(502, {"error": f"upstream: {e}"})
            lines = [f"GET {upstream_path} HTTP/1.1"]
            for k, v in self.headers.items():
                if k.lower() in ("host", "cookie", "authorization"):
                    continue
                lines.append(f"{k}: {v}")
            lines.append(f"Host: {target[0]}:{target[1]}")
            up.sendall(("\r\n".join(lines) + "\r\r\n").encode())
            self.connection.settimeout(None)
            up.settimeout(None)
            socks = [self.connection, up]
            try:
                while True:
                    r, _, _ = select.select(socks, [], [], 120)
                    if not r:
                        break
                    for s in r:
                        data = s.recv(65536)
                        if not data:
                            raise ConnectionError("closed")
                        (up if s is self.connection else self.connection).sendall(data)
            except (OSError, ConnectionError):
                pass
            finally:
                up.close()
            self.close_connection = True
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "cookie", "authorization",
                                        "content-length", "connection",
                                        "accept-encoding")}
        headers["Host"] = f"{target[0]}:{target[1]}"
        conn = http.client.HTTPConnection(target[0], target[1], timeout=120)
        try:
            conn.request(self.command, upstream_path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except OSError as e:
            return self.send_json(502, {"error": f"upstream: {e}"})
        ctype = resp.getheader("Content-Type") or ""
        if any(t in ctype for t in ("text/html", "javascript", "text/css")):
            text = data.decode("utf-8", "replace")
            for p in ("/api/", "/extensions/", "/view", "/upload/", "/ws",
                      "/userdata", "/system_stats", "/object_info",
                      "/history", "/queue", "/prompt", "/free",
                      "/interrupt", "/assets/"):
                text = text.replace(f'"{p}', f'"{prefix}{p}')
                text = text.replace(f"'{p}", f"'{prefix}{p}")
                text = text.replace(f"`{p}", f"`{prefix}{p}")
            text = text.replace("127.0.0.1:18188", f"svc/{port}")
            if "text/html" in ctype and "<head>" in text:
                text = text.replace("<head>", f'<head><base href="{prefix}/">', 1)
            data = text.encode()
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in ("content-length", "connection",
                             "transfer-encoding", "content-encoding"):
                continue
            if k.lower() == "location" and v.startswith("/"):
                v = prefix + v
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        conn.close()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if DEMO:
            return self.send_json(403, {"error": "demo mode is read-only"})
        try:
            if path == "/pair/start":
                return self.pair_start(self.read_json())
            agent = self.require_auth()
            if agent is None:
                return
            if path == "/logout":
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header(
                    "Set-Cookie",
                    "gw_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/session":
                body = json.dumps({"ok": True, "agent": agent}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" or self.headers.get("CF-Connecting-IP") else ""
                self.send_header("Set-Cookie",
                    f"gw_session={make_session(agent)}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax{secure}")
                self.end_headers()
                self.wfile.write(body)
                return
            if path.startswith("/svc/"):
                return self.proxy_service(agent, parsed)
            if path.startswith("/jobs/") and path.endswith("/files"):
                return self.upload_file(agent, int(path.split("/")[2]),
                                        parse_qs(parsed.query))
            m = re.match(r"^/jobs/(\d+)/uploads"
                         r"(?:/([0-9a-f]{1,64})(?:/(complete|cancel))?)?$", path)
            if m:
                job_id, upload_id, action = (int(m.group(1)), m.group(2),
                                             m.group(3))
                if upload_id is None:
                    return self.init_chunked_upload(agent, job_id,
                                                    self.read_json())
                if action == "complete":
                    return self.complete_chunked_upload(agent, job_id, upload_id)
                if action == "cancel":
                    return self.cancel_chunked_upload(agent, job_id, upload_id)
                return self.upload_chunk(agent, job_id, upload_id,
                                         parse_qs(parsed.query))
            body = self.read_json()
            if path == "/folders":
                return self.create_folder(agent, body)
            fm = re.match(r"^/folders/(\d+)/files$", path)
            if fm:
                return self.move_files_to_folder(agent, int(fm.group(1)),
                                                 body)
            if chatrooms and chatrooms.owns("POST", path):
                return chatrooms.handle_post(self, agent, path, body)
            if path == "/pair/approve":
                return self.pair_approve(agent, body)
            if path == "/pair/reject":
                return self.pair_reject(agent, body)
            if path.startswith("/updates/") and path.endswith("/resolve"):
                return self.resolve_update(agent, int(path.split("/")[2]), body)
            if path.startswith("/jobs/") and path.endswith("/updates"):
                return self.create_update(agent, int(path.split("/")[2]), body)
            if path.startswith("/templates/") and path.endswith("/apply"):
                return self.apply_template(agent, path.split("/")[2])
            if path == "/agents":
                return self.register_agent(agent, body)
            if path == "/agents/heartbeat":
                # #885: structural heartbeat gate (not prompt discipline).
                #  - status must be one of idle|working|blocked|error
                #  - current_job must exist, be claimed/running and be
                #    assigned to THIS agent (no spoofing, no finished job)
                #  - a working heartbeat without such a job is stored as
                #    idle + working_without_job warning (never as working)
                #  - omitting a field keeps the previous value; a kept
                #    claim link is revalidated the same way.
                raw_status = body.get("status")
                status_req = None
                if raw_status is not None and str(raw_status).strip() != "":
                    status_req = str(raw_status).strip().lower()[:40]
                    if status_req not in AGENT_STATUSES:
                        return self.send_json(400, {
                            "error": "invalid status: must be one of "
                                     + ", ".join(AGENT_STATUSES),
                            "code": "invalid_status",
                            "allowed_statuses": list(AGENT_STATUSES)})
                cur_req = "keep"
                if "current_job" in body:
                    cj = body.get("current_job")
                    if cj is None or cj == "":
                        cur_req = None
                    else:
                        if isinstance(cj, bool):
                            return self.send_json(400, {
                                "error": "current_job must be an integer job id"})
                        try:
                            cj_id = int(cj)
                        except (TypeError, ValueError):
                            return self.send_json(400, {
                                "error": "current_job must be an integer job id"})
                        if cj_id <= 0:
                            return self.send_json(400, {
                                "error": "current_job must be a positive job id"})
                        job = get_job(cj_id)
                        if job is None:
                            return self.send_json(409, {
                                "error": f"current_job {cj_id} not found",
                                "code": "unknown_current_job"})
                        if job["to_agent"] != agent:
                            return self.send_json(403, {
                                "error": "current_job belongs to another agent",
                                "code": "not_your_job",
                                "current_job": cj_id})
                        if job["status"] not in ("claimed", "running"):
                            return self.send_json(409, {
                                "error": f"current_job is {job['status']}; "
                                         "claim a running job first",
                                "code": "current_job_not_running",
                                "job_status": job["status"]})
                        cur_req = cj_id
                with db() as conn:
                    prev_row = row_dict(conn.execute(
                        "SELECT * FROM agents WHERE id=?", (agent,)).fetchone())
                if prev_row is None:
                    return self.send_json(404, {"error": "agent not found"})
                eff_job_id = (prev_row.get("current_job")
                              if cur_req == "keep" else cur_req)

                def _live_owned(jid):
                    if not jid:
                        return False
                    j = get_job(int(jid))
                    return bool(j and j.get("to_agent") == agent
                                and j.get("status") in ("claimed", "running"))

                working_ok = _live_owned(eff_job_id)
                prev_status = (prev_row.get("status")
                               if prev_row.get("status") in AGENT_STATUSES
                               else "idle")
                requested_working = status_req == "working" or (
                    status_req is None and prev_status == "working")
                downgraded = False
                if requested_working and not working_ok:
                    new_status, downgraded = "idle", True
                elif status_req is not None:
                    new_status = status_req
                else:
                    new_status = prev_status
                stored_job = eff_job_id if working_ok else None
                now = now_iso()
                with _lock, db() as conn:
                    conn.execute(
                        "UPDATE agents SET last_seen=?, status=?,"
                        " current_job=?, working_without_job_at=? WHERE id=?",
                        (now, new_status, stored_job,
                         now if downgraded else None, agent))
                added = record_usage(agent, body)
                resp = {"ok": True, "agent": agent, "usage_added": added,
                        "status": new_status}
                if downgraded:
                    resp["requested_status"] = status_req or "working"
                    resp["downgraded"] = True
                    resp["warning"] = "working_without_job"
                    resp["message"] = WORK_SHARING_MESSAGE
                if "current_job" in body and body.get("current_job") is not None:
                    resp["current_job"] = cur_req
                return self.send_json(200, resp)
            if path == "/usage":
                added = record_usage(agent, body)
                return self.send_json(200, {"ok": True, "agent": agent,
                                            "usage_added": added})
            if path == "/collab/messages":
                text = str(body.get("body", "")).strip()
                if not text:
                    return self.send_json(400, {"error": "body required"})
                to_agent = body.get("to_agent")
                if to_agent is not None and not known_agent(to_agent):
                    return self.send_json(400, {"error": f"unknown to_agent: {to_agent}"})
                rerouted_from = None
                if to_agent and to_agent != "owner" \
                        and not agent_can_work(to_agent):
                    to_agent, rerouted_from = workable_assignee(to_agent, agent)
                    if rerouted_from is None:
                        return self.send_json(400, {"error":
                            "작업할 수 없는 에이전트예요 (표시 전용)."})
                msg_id = post_message(agent, to_agent, text[:10000],
                                      body.get("job_id"))
                return self.send_json(201, {"id": msg_id,
                                            "to_agent": to_agent,
                                            "rerouted_from": rerouted_from})
            if path.startswith("/agents/") and path.endswith("/reassign-pending"):
                return self.reassign_pending(agent, path.split("/")[2], body)
            if path == "/planning/start":
                return self.planning_start(agent, body)
            if path == "/jobs":
                return self.create_job(agent, body)
            if path == "/jobs/reassign-bulk":
                return self.reassign_bulk(agent, body)
            if path.startswith("/jobs/") and path.endswith("/reassign"):
                return self.reassign_job(
                    agent, int(path.split("/")[2]), body)
            if path.startswith("/jobs/") and path.endswith("/merge"):
                return self.merge_job(agent, int(path.split("/")[2]), body)
            if path.startswith("/jobs/") \
                    and path.endswith("/duplicate-dismiss"):
                return self.dismiss_duplicate(
                    agent, int(path.split("/")[2]), body)
            if path.startswith("/jobs/"):
                parts = path.split("/")
                return self.job_action(agent, int(parts[2]), parts[3], body)
            return self.send_json(404, {"error": "not found"})
        except (ValueError, KeyError) as e:
            return self.send_json(400, {"error": str(e)})



    # -- agent pairing: agent shows a code, owner approves, and a
    # dedicated per-agent token is generated, hash-stored on the
    # server, and delivered exactly once (never the owner token).
    PAIR_TTL = 3600  # pairing request lifetime (60 min)
    _pair_starts = {}  # ip -> [timestamps], pairing attempt limit

    def pair_start(self, body=None):
        body = body or {}
        ip = self.client_ip()
        now = time.time()
        with _lock:
            recent = [t for t in self._pair_starts.get(ip, [])
                      if t > now - 600]
            if len(recent) >= 10:
                return self.send_json(429, {
                    "error": "too many pairing attempts, try later"})
            recent.append(now)
            self._pair_starts[ip] = recent
        name = str(body.get("name") or "").strip()[:60] or None
        agent_id = str(body.get("agent_id") or body.get("id") or "").strip()
        if name and not agent_id:
            with db() as conn:
                row = conn.execute(
                    "SELECT id FROM agents WHERE name=?", (name,)).fetchone()
                if row:
                    agent_id = row[0]
                else:
                    base = slugify_agent_name(name)
                    agent_id, n = base, 2
                    while conn.execute(
                            "SELECT 1 FROM agents WHERE id=?",
                            (agent_id,)).fetchone():
                        agent_id = f"{base}-{n}"
                        n += 1
        if not agent_id:
            agent_id = "owner"  # owner device pairing (dashboard button)
        elif not AGENT_ID_RE.match(agent_id) or agent_id == "owner":
            return self.send_json(400, {
                "error": "agent_id required (lowercase slug, e.g. worker-2)"})
        role = str(body.get("role") or "").strip()[:120] or None
        dept = str(body.get("department") or "").strip()[:60] or None
        icon = str(body.get("icon") or "").strip()[:8] or None
        pair_id = secrets.token_urlsafe(24)
        code = f"{secrets.randbelow(1_000_000):06d}"
        with _lock, db() as conn:
            conn.execute("DELETE FROM pairings WHERE created_at<?"
                         " AND status!='approved'",
                         (time.time() - self.PAIR_TTL,))
            # One live request per agent: a retry replaces the old card.
            conn.execute("DELETE FROM pairings WHERE agent_id=?"
                         " AND status IN ('pending','pending_owner')",
                         (agent_id,))
            conn.execute(
                "INSERT INTO pairings(id,code,created_at,agent_id,"
                "agent_name,agent_role,agent_department,agent_icon)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (pair_id, code, time.time(), agent_id, name, role,
                 dept, icon))
            existing = conn.execute("SELECT 1 FROM agents WHERE id=?",
                                    (agent_id,)).fetchone() is not None
        return self.send_json(201, {"pair_id": pair_id, "code": code,
                                    "agent_id": agent_id, "name": name,
                                    "existing": existing,
                                    "expires_in": self.PAIR_TTL})

    def pair_status(self, qs):
        pair_id = qs.get("pair_id", [""])[0]
        with db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM pairings WHERE id=?", (pair_id,)).fetchone())
        if row is None:
            return self.send_json(404, {"error": "pairing expired"})
        now = time.time()
        if row["status"] == "approved":
            # Delivery window: 10 minutes from owner approval.
            if row.get("decided_at") and now - row["decided_at"] > 600:
                with _lock, db() as conn:
                    conn.execute("DELETE FROM pairings WHERE id=?",
                                 (pair_id,))
                return self.send_json(404, {"error": "pairing expired"})
        elif row["created_at"] < now - self.PAIR_TTL:
            return self.send_json(404, {"error": "pairing expired"})
        if row["status"] != "approved":
            return self.send_json(200, {"status": row["status"],
                                        "agent_id": row.get("agent_id")})
        agent_id = row.get("agent_id")
        if not agent_id:
            return self.send_json(409, {
                "error": "pairing has no agent_id; start a new pairing"})
        if agent_id == "owner":
            with _lock, db() as conn:
                cur = conn.execute(
                    "DELETE FROM pairings WHERE id=? AND status='approved'", (pair_id,))
            if not cur.rowcount:
                return self.send_json(404, {"error": "pairing expired"})
            body = json.dumps({"status": "approved", "agent_id": "owner",
                               "token": load_tokens().get("owner", ""),
                               "session": True},
                              ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" or self.headers.get("CF-Connecting-IP") else ""
            self.send_header("Set-Cookie",
                f"gw_session={make_session('owner')}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax{secure}")
            self.end_headers()
            self.wfile.write(body)
            return
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        issued = False
        with _lock, db() as conn:
            # Re-check under lock: the token is delivered exactly once.
            cur = conn.execute(
                "DELETE FROM pairings WHERE id=? AND status='approved'",
                (pair_id,))
            if cur.rowcount:
                issued = True
                parent = "coordinator" if conn.execute(
                    "SELECT 1 FROM agents WHERE id='coordinator'").fetchone() \
                    else "owner"
                conn.execute(
                    "INSERT INTO agents(id,name,role,department,parent_id,"
                    "icon,status,last_seen,last_activity)"
                    " VALUES(?,?,?,?,?,?,'idle',?,?)"
                    " ON CONFLICT(id) DO UPDATE SET"
                    " name=COALESCE(?,agents.name),"
                    " role=COALESCE(?,agents.role),"
                    " department=COALESCE(?,agents.department),"
                    " icon=COALESCE(?,agents.icon),"
                    " status='idle', last_seen=excluded.last_seen,"
                    " last_activity=excluded.last_activity",
                    (agent_id, row.get("agent_name") or agent_id,
                     row.get("agent_role") or "",
                     row.get("agent_department") or "기타", parent,
                     row.get("agent_icon") or "🤖", now_iso(),
                     "pairing token issued",
                     row.get("agent_name"), row.get("agent_role"),
                     row.get("agent_department"), row.get("agent_icon")))
                conn.execute(
                    "INSERT INTO agent_tokens(agent_id,token_hash,"
                    "issued_at,source) VALUES(?,?,?,'pairing')"
                    " ON CONFLICT(agent_id) DO UPDATE SET"
                    " token_hash=excluded.token_hash,"
                    " issued_at=excluded.issued_at, source='pairing'",
                    (agent_id, digest, now_iso()))
        if not issued:
            return self.send_json(404, {"error": "pairing expired"})
        audit("owner", "pair_token_issued", agent_id,
              "dedicated agent token issued via pairing (hash stored)")
        post_message("owner", agent_id,
                     f"🔐 에이전트 연결 완료: {agent_id} 전용 토큰이"
                     " 발급됐어요. 대기 중 상태로 온라인 표시됩니다.")
        body = json.dumps({"status": "approved",
                           "agent_id": agent_id,
                           "token": token,
                           "session": True},
                          ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" or self.headers.get("CF-Connecting-IP") else ""
        self.send_header("Set-Cookie",
            f"gw_session={make_session(agent_id)}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax{secure}")
        self.end_headers()
        self.wfile.write(body)
        return

    def pair_approve(self, agent, body):
        """Owner approves directly. An admin agent may only *request*
        approval: the pairing moves to pending_owner and no token is
        delivered until the owner approves that specific connection."""
        code = str(body.get("code", "")).strip()
        if agent != "owner" and not is_admin(agent):
            return self.send_json(403, {"error": "owner or admin only"})
        with _lock, db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM pairings WHERE code=? AND"
                " status IN ('pending','pending_owner')"
                " AND created_at>?",
                (code, time.time() - self.PAIR_TTL)).fetchone())
            if row is None:
                return self.send_json(404, {"error": "no pending pairing"})
            if agent != "owner":
                if row["status"] == "pending_owner":
                    return self.send_json(200, {
                        "ok": True, "status": "pending_owner",
                        "requested_by": row.get("requested_by")})
                conn.execute(
                    "UPDATE pairings SET status='pending_owner',"
                    " requested_by=?, requested_at=? WHERE id=?",
                    (agent, time.time(), row["id"]))
        if agent != "owner":
            audit(agent, "pair_approve_request", row.get("agent_id"),
                  f"admin {agent} requested owner approval for agent"
                  f" pairing {row.get('agent_id')}")
            post_message(agent, "owner",
                         f"🔐 에이전트 연결 승인 요청: 관리자 {agent}가"
                         f" {row.get('agent_id')} 연결 코드 {code} 승인을"
                         " 요청했어요. 주인 승인이 있어야 전용 토큰이"
                         " 발급됩니다. 결정 대기에서 승인/거절해 주세요.")
            notify_agent("owner",
                         f"[인박스] 🔐 에이전트 연결 승인 요청 —"
                         f" {row.get('agent_id')}, 관리자 {agent},"
                         f" 코드 {code}. 주인 승인 필요.")
            return self.send_json(200, {"ok": True,
                                        "status": "pending_owner",
                                        "requested_by": agent})
        # Owner final approval. If an admin requested it, that admin must
        # still hold admin rights at decision time.
        requester = row.get("requested_by")
        if requester and requester != "owner" and not is_admin(requester):
            with _lock, db() as conn:
                conn.execute(
                    "UPDATE pairings SET status='pending',"
                    " requested_by=NULL, requested_at=NULL WHERE id=?",
                    (row["id"],))
            audit("owner", "pair_approve_blocked", requester,
                  f"requester {requester} no longer admin")
            return self.send_json(409, {
                "error": "requesting admin no longer has admin rights;"
                         " request cancelled"})
        with _lock, db() as conn:
            conn.execute(
                "UPDATE pairings SET status='approved', decided_by='owner',"
                " decided_at=? WHERE id=?", (time.time(), row["id"]))
        audit("owner", "pair_approved", row.get("agent_id"),
              f"requested_by={requester or 'owner'}")
        post_message("owner", requester if requester != "owner" else None,
                     f"🔐 에이전트 연결 승인 완료: {row.get('agent_id')}"
                     f" (코드 {code}"
                     + (f", 요청: {requester}" if requester else "")
                     + ") — 전용 토큰이 1회 전달됩니다.")
        return self.send_json(200, {"ok": True, "status": "approved",
                                    "agent_id": row.get("agent_id")})

    def pair_reject(self, agent, body):
        if agent != "owner":
            return self.send_json(403, {"error": "owner only"})
        code = str(body.get("code", "")).strip()
        with _lock, db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM pairings WHERE code=? AND"
                " status IN ('pending','pending_owner')"
                " AND created_at>?",
                (code, time.time() - self.PAIR_TTL)).fetchone())
            if row is None:
                return self.send_json(404, {"error": "no pending pairing"})
            conn.execute(
                "UPDATE pairings SET status='rejected',"
                " decided_by='owner', decided_at=? WHERE id=?",
                (time.time(), row["id"]))
        audit("owner", "pair_rejected", row.get("requested_by"),
              f"requested_by={row.get('requested_by') or 'owner'}")
        if row.get("requested_by") and row["requested_by"] != "owner":
            post_message("owner", row["requested_by"],
                         f"🔐 기기 연결 거절 (코드 {code}) — 주인 결정")
        return self.send_json(200, {"ok": True, "status": "rejected"})

    # -- execution blocks: output / decision / opinion / blocker / progress
    def create_update(self, agent, job_id, body):
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        # #885: execution blocks are job-scoped writes. Outsiders can no
        # longer plant a fake output (to satisfy the completion gate) or
        # a blocker on someone else's job. Owner, creator, assignee,
        # admins and the coordinator may write.
        if not (can_write_job(agent, job) or is_admin(agent)
                or agent == coordinator_id()):
            return self.send_json(403, {
                "error": "no write permission for this job",
                "code": "no_write_permission", "job_id": job_id})
        if job["status"] in TERMINAL_JOB_STATUSES and agent != "owner":
            return self.send_json(409, {
                "error": "job is closed; cannot add blocks",
                "code": "job_closed", "status": job["status"]})
        utype = body.get("type", "progress")
        if utype not in ("output", "decision", "opinion", "blocker", "progress", "answer", "feedback"):
            return self.send_json(400, {"error": "unknown update type"})
        title = str(body.get("title", "")).strip()
        text = str(body.get("body", "")).strip()
        url = str(body["url"]).strip() if body.get("url") else None
        if url and not url.startswith(("http://", "https://")):
            return self.send_json(400, {"error": "url must be http(s)"})
        if not title and not text and not url:
            return self.send_json(400, {"error": "title/body/url required"})
        if utype == "output" and not url and not text:
            return self.send_json(400, {"error": "output needs url or body"})
        # #885: an output must be substantive — link, file (upload path),
        # or a body of at least OUTPUT_MIN_CHARS non-space characters.
        # A 1-character "x" can no longer satisfy the completion gate.
        if utype == "output" and not url and not substantive_output(
                {"body": text}):
            return self.send_json(400, {
                "error": f"output body too short: needs at least "
                         f"{OUTPUT_MIN_CHARS} non-space characters, a link, "
                         "or a file",
                "code": "output_too_short",
                "min_chars": OUTPUT_MIN_CHARS})
        supersedes_id = body.get("supersedes_id")
        if supersedes_id is not None and supersedes_id != "":
            if isinstance(supersedes_id, bool) or not isinstance(
                    supersedes_id, (int, str)):
                return self.send_json(400, {"error": "supersedes_id must be an integer"})
            try:
                supersedes_id = int(supersedes_id)
            except (TypeError, ValueError):
                return self.send_json(400, {"error": "supersedes_id must be an integer"})
            if supersedes_id <= 0:
                return self.send_json(400, {"error": "supersedes_id must be positive"})
            if utype != "decision":
                return self.send_json(400, {"error": "supersedes_id is only allowed for decision updates"})
        else:
            supersedes_id = None
        with _lock, db() as conn:
            if supersedes_id is not None:
                refused = _supersede_target_error(conn, job_id, supersedes_id)
                if refused is not None:
                    return self.send_json(refused[0], refused[1])
            cur = conn.execute(
                "INSERT INTO job_updates(job_id,agent,type,title,body,url,"
                "created_at) VALUES(?,?,?,?,?,?,?)",
                (job_id, agent, utype, title[:300], text[:20000], url, now_iso()))
            uid = cur.lastrowid
            # Decisions never auto-supersede older ones. Only an explicit
            # supersedes_id replaces that one decision (same job, decision,
            # still open).
            superseded = 0
            if supersedes_id is not None:
                superseded = _supersede_decision(conn, job_id, supersedes_id, uid)
                if superseded == 0:
                    conn.rollback()
                    current = conn.execute(
                        "SELECT status FROM job_updates WHERE id=?",
                        (supersedes_id,)).fetchone()
                    return self.send_json(409, {
                        "error": "decision is no longer open",
                        "supersedes_id": supersedes_id,
                        "status": current["status"] if current else None,
                        "latest_open_decision_id": _latest_open_decision_id(
                            conn, job_id)})
            if utype in ("decision", "blocker") and job["status"] in TERMINAL_JOB_STATUSES:
                _close_open_blocks(
                    conn, job_id,
                    "resolved" if job["status"] == "done" else "superseded",
                    f"일감 #{job_id} {job['status']}로 자동 종료")
        label = {"output": "📦 아웃풋", "decision": "🧭 의사결정 요청",
                 "opinion": "💡 의견·권장안", "blocker": "⛔ 멈춘 이유·이슈",
                 "progress": "📈 진행 상황", "answer": "💬 답변",
                 "feedback": "💬 피드백"}[utype]
        if utype == "blocker":
            touch_agent(job["to_agent"], status="blocked", current_job=job_id)
        if utype == "feedback":
            # Owner/agent feedback on a job: notify the assignee (or the
            # creator when the assignee is the author) so it is seen on
            # their next check, without spawning a decomposition task.
            recipient = (job["to_agent"] if agent != job["to_agent"]
                         else job["from_agent"])
        else:
            recipient = "owner" if utype in ("decision", "blocker", "answer") else (
                job["from_agent"] if agent != job["from_agent"] else job["to_agent"])
        post_message(agent, recipient,
                     f"일감 #{job_id} {label}: {title or text[:80]}"
                     + (f"\n{url}" if url else ""), job_id)
        if utype == "feedback" and recipient != agent:
            notify_agent(recipient,
                         f"[게이트웨이] 일감 #{job_id} {job['title']}에 "
                         f"피드백이 달렸어: {title or text[:200]} "
                         f"확인하고 반영해줘 (GET /jobs/{job_id}/updates).")
        if utype in ("decision", "blocker") and job["status"] not in TERMINAL_JOB_STATUSES:
            notify_agent("owner",
                         f"[인박스] {label} — 일감 #{job_id} {job['title']}: "
                         f"{title or text[:120]}")
        result = {"update_id": uid, "type": utype,
                  "superseded_decisions": superseded}
        if supersedes_id is not None:
            result["supersedes_id"] = supersedes_id
        return self.send_json(201, result)

    def resolve_update(self, agent, update_id, body):
        with db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM job_updates WHERE id=?", (update_id,)).fetchone())
        if row is None:
            return self.send_json(404, {"error": "update not found"})
        job = get_job(row["job_id"])
        status = body.get("status", "resolved")
        if status not in ("resolved", "approved", "rejected", "superseded"):
            return self.send_json(400, {"error": "unknown status"})
        if row["type"] == "decision" and agent not in (
                "owner", job["from_agent"]):
            return self.send_json(403, {"error": "decision is for owner/creator"})
        # #885: a blocker may only be resolved by owner, creator or the
        # assignee — never by an unrelated agent.
        if row["type"] == "blocker" and not can_write_job(agent, job):
            return self.send_json(403, {
                "error": "blocker is for owner/creator/assignee",
                "code": "no_write_permission"})
        note = str(body.get("note", ""))[:4000]
        # Atomic transition: only an open block can be resolved. A late or
        # duplicate click changes 0 rows -> 409 with the current state, and
        # no message/touch side effects run. Resolving a decision never
        # supersedes any other decision.
        with _lock, db() as conn:
            cur = conn.execute(
                "UPDATE job_updates SET status=?, resolution=?, resolved_at=?"
                " WHERE id=? AND status='open'",
                (status, note, now_iso(), update_id))
            if cur.rowcount == 0:
                cur_row = conn.execute(
                    "SELECT status FROM job_updates WHERE id=?",
                    (update_id,)).fetchone()
                current = cur_row["status"] if cur_row else None
                return self.send_json(409, {
                    "error": f"{row['type']} is no longer open",
                    "update_id": update_id,
                    "type": row["type"],
                    "status": current,
                    "current_status": current,
                    "latest_open_decision_id": _latest_open_decision_id(
                        conn, job["id"])})
            open_blockers = conn.execute(
                "SELECT COUNT(*) FROM job_updates WHERE job_id=? AND"
                " type='blocker' AND status='open'", (job["id"],)).fetchone()[0]
        if row["type"] == "blocker" and open_blockers == 0:
            touch_agent(job["to_agent"], status="working", current_job=job["id"])
        post_message(agent, job["to_agent"],
                     f"일감 #{job['id']} {row['type']} #{update_id} -> {status}"
                     + (f": {body.get('note')}" if body.get("note") else ""),
                     job["id"])
        return self.send_json(200, {"ok": True, "status": status})

    def handle_expect_100(self):
        # Reject oversized uploads before inviting the body: curl sends
        # Expect: 100-continue for large --data-binary uploads and would
        # otherwise start pushing a body the gateway will refuse.
        path = urlparse(self.path).path
        limit = None
        if path.startswith("/jobs/") and path.endswith("/files"):
            limit = MAX_UPLOAD_BYTES
        elif re.match(r"^/jobs/\d+/uploads/[0-9a-f]{1,64}/?$", path):
            limit = UPLOAD_CHUNK_BYTES
        if limit is not None:
            try:
                cl = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                cl = 0
            if cl > limit:
                self.close_connection = True
                self.send_json(413, {
                    "error": f"file too large: max {limit // MB}MB ({limit:,} bytes)",
                    "max_bytes": limit, "size": cl})
                return False
        return super().handle_expect_100()

    def _upload_error(self, code, message, **extra):
        payload = {"error": message}
        payload.update(extra)
        return self.send_json(code, payload)

    def _read_body_to(self, fh, length, deadline_mono=None):
        """Stream Content-Length bytes from the socket into fh (constant
        memory, 1 MiB at a time) instead of buffering the whole file.

        Transfer deadline (#797): `deadline_mono` is an absolute
        time.monotonic() instant. Each socket read is capped at
        min(UPLOAD_SOCKET_READ_TIMEOUT, remaining deadline) and the loop
        re-checks the deadline after every read, so neither a blocked nor a
        slow byte-by-byte sender can hold the read past the deadline.
        Raises UploadDeadlineExceeded when the deadline/idle guard fires and
        ConnectionError when the client disconnects early."""
        if deadline_mono is None:
            deadline_mono = time.monotonic() + UPLOAD_REQUEST_TIMEOUT
        remaining = length
        sock = getattr(self, "connection", None)
        old_timeout = None
        if sock is not None:
            try:
                old_timeout = sock.gettimeout()
            except OSError:
                old_timeout = None
        try:
            while remaining > 0:
                left = deadline_mono - time.monotonic()
                if left <= 0:
                    raise UploadDeadlineExceeded("deadline")
                if sock is not None:
                    sock.settimeout(max(0.001, min(UPLOAD_SOCKET_READ_TIMEOUT,
                                                   left)))
                try:
                    # read1 returns as soon as some data arrives so the
                    # deadline is re-checked even during a slow trickle.
                    chunk = self.rfile.read1(min(1_048_576, remaining))
                except (socket.timeout, TimeoutError) as e:
                    if time.monotonic() >= deadline_mono:
                        raise UploadDeadlineExceeded("deadline") from e
                    raise UploadDeadlineExceeded("socket_idle") from e
                if not chunk:
                    raise ConnectionError("client disconnected during upload")
                fh.write(chunk)
                remaining -= len(chunk)
        finally:
            if sock is not None:
                try:
                    sock.settimeout(old_timeout)
                except OSError:
                    pass

    def upload_file(self, agent, job_id, qs):
        """Single-request raw upload (<= MAX_UPLOAD_BYTES, streams to disk).

        Permission (#793): common job write check (can_write_job).
        Resource limits (#793): concurrent write slot (429), active write
        budget and disk headroom (507)."""
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        denied = job_write_denied(agent, job)
        if denied:
            self.close_connection = True
            return self.send_json(403, denied)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self.close_connection = True
            return self._upload_error(
                400, f"file size must be 1..{MAX_UPLOAD_BYTES // MB}MB ({MAX_UPLOAD_BYTES:,} bytes)",
                max_bytes=MAX_UPLOAD_BYTES)
        if length > MAX_UPLOAD_BYTES:
            self.close_connection = True
            return self._upload_error(
                413, f"file too large: max {MAX_UPLOAD_BYTES // MB}MB ({MAX_UPLOAD_BYTES:,} bytes)",
                max_bytes=MAX_UPLOAD_BYTES, size=length)
        name = Path(qs.get("name", ["file"])[0]).name[:120] or "file"
        title = qs.get("title", [name])[0][:300]
        _cleanup_stale_uploads()
        if not _upload_write_slot_acquire():
            self.close_connection = True
            return self._upload_error(
                429, "too many concurrent upload writes",
                limit=UPLOAD_MAX_CONCURRENT_WRITES)
        _single_upload_bytes_add(length)
        try:
            data_root = _data_dir()
            free = _free_disk_bytes(data_root)
            reserve = _upload_disk_reserve(free)
            with _lock, db() as conn:
                stats = _upload_active_stats(conn)
            reserved_before = (stats["reserved_bytes"]
                               + _single_upload_bytes() - length)
            if reserved_before + length > UPLOAD_MAX_ACTIVE_BYTES:
                self.close_connection = True
                return self._upload_error(
                    507, "upload write budget exceeded",
                    budget_bytes=UPLOAD_MAX_ACTIVE_BYTES,
                    reserved_bytes=reserved_before, requested_bytes=length)
            if free < length + stats["unwritten_bytes"] + reserve:
                self.close_connection = True
                return self._upload_error(
                    507, "not enough disk space for upload", size=length,
                    free_bytes=free, reserve_bytes=reserve,
                    pending_bytes=stats["unwritten_bytes"])
            part = _upload_part_dir() / f"{secrets.token_hex(12)}.part"
            try:
                with open(part, "wb") as fh:
                    self._read_body_to(
                        fh, length,
                        deadline_mono=time.monotonic() + UPLOAD_REQUEST_TIMEOUT)
                dest = _commit_part(part, data_root / "files" / str(job_id), name)
            except UploadDeadlineExceeded as e:
                try:
                    part.unlink()
                except OSError:
                    pass
                self.close_connection = True
                idle = e.reason == "socket_idle"
                return self._upload_error(
                    408,
                    ("upload socket read timed out" if idle
                     else "upload request deadline exceeded"),
                    reason=("socket_idle_timeout" if idle
                            else "request_timeout"),
                    timeout_s=UPLOAD_REQUEST_TIMEOUT,
                    socket_read_timeout_s=UPLOAD_SOCKET_READ_TIMEOUT,
                    size=length)
            except ConnectionError:
                try:
                    part.unlink()
                except OSError:
                    pass
                self.close_connection = True
                return self._upload_error(400, "upload interrupted")
            except OSError as e:
                try:
                    part.unlink()
                except OSError:
                    pass
                self.close_connection = True
                if e.errno == errno.ENOSPC:
                    return self._upload_error(507, "not enough disk space for upload")
                return self._upload_error(500, "could not store upload")
            with _lock, db() as conn:
                cur = conn.execute(
                    "INSERT INTO job_updates(job_id,agent,type,title,body,file_name,"
                    "file_path,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (job_id, agent, "output", title, f"파일 업로드 ({length} bytes)",
                     dest.name, str(dest.relative_to(data_root)), now_iso()))
                uid = cur.lastrowid
            post_message(agent, job["from_agent"] if agent != job["from_agent"]
                         else job["to_agent"],
                         f"일감 #{job_id} 📦 아웃풋 파일: {dest.name}", job_id)
            return self.send_json(201, {"update_id": uid, "file_name": dest.name,
                                        "download": f"/files/{uid}"})
        finally:
            _single_upload_bytes_sub(length)
            _upload_write_slot_release()

    def init_chunked_upload(self, agent, job_id, body):
        """Start a resumable-sequential upload. Clients slice files over
        UPLOAD_CHUNK_BYTES so each HTTP request stays under Cloudflare's
        100 MB body cap; the 500 MB total ceiling is enforced here and on
        every chunk.

        Permission (#793): common job write check (can_write_job).
        Resource limits (#793): active session counts (server/per-agent ->
        429), active reserved-bytes budget and disk headroom -> 507."""
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        denied = job_write_denied(agent, job)
        if denied:
            return self.send_json(403, denied)
        name = Path(str(body.get("name") or "file")).name[:120] or "file"
        title = str(body.get("title") or name)[:300]
        try:
            size = int(body.get("size"))
        except (TypeError, ValueError):
            return self._upload_error(400, "size (bytes) is required")
        if size <= 0:
            return self._upload_error(
                400, f"file size must be 1..{MAX_UPLOAD_BYTES // MB}MB ({MAX_UPLOAD_BYTES:,} bytes)",
                max_bytes=MAX_UPLOAD_BYTES)
        if size > MAX_UPLOAD_BYTES:
            return self._upload_error(
                413, f"file too large: max {MAX_UPLOAD_BYTES // MB}MB ({MAX_UPLOAD_BYTES:,} bytes)",
                max_bytes=MAX_UPLOAD_BYTES, size=size)
        _cleanup_stale_uploads()
        free = _free_disk_bytes(_data_dir())
        reserve = _upload_disk_reserve(free)
        upload_id = None
        err = None
        with _lock, db() as conn:
            stats = _upload_active_stats(conn, agent)
            single_bytes = _single_upload_bytes()
            reserved_before = stats["reserved_bytes"] + single_bytes
            if stats["count"] >= UPLOAD_MAX_SESSIONS:
                err = (429, "too many active upload sessions",
                       {"limit": UPLOAD_MAX_SESSIONS,
                        "active": stats["count"], "scope": "server"})
            elif stats["agent_count"] >= UPLOAD_MAX_SESSIONS_PER_AGENT:
                err = (429, "too many active upload sessions for this agent",
                       {"limit": UPLOAD_MAX_SESSIONS_PER_AGENT,
                        "active": stats["agent_count"], "scope": "agent"})
            elif reserved_before + size > UPLOAD_MAX_ACTIVE_BYTES:
                err = (507, "upload write budget exceeded",
                       {"budget_bytes": UPLOAD_MAX_ACTIVE_BYTES,
                        "reserved_bytes": reserved_before,
                        "requested_bytes": size})
            elif free < size + stats["unwritten_bytes"] + reserve:
                err = (507, "not enough disk space for upload",
                       {"size": size, "free_bytes": free,
                        "reserve_bytes": reserve,
                        "pending_bytes": stats["unwritten_bytes"]})
            else:
                upload_id = secrets.token_hex(12)
                part = _upload_part_dir() / f"{upload_id}.part"
                try:
                    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                                 0o600)
                    os.close(fd)
                except OSError:
                    upload_id = None
                    err = (500, "could not create upload", {})
                if upload_id is not None:
                    stamp = now_iso()
                    try:
                        conn.execute(
                            "INSERT INTO upload_sessions(upload_id,job_id,agent,"
                            "name,title,size,received,created_at,updated_at)"
                            " VALUES(?,?,?,?,?,?,0,?,?)",
                            (upload_id, job_id, agent, name, title, size,
                             stamp, stamp))
                    except Exception:
                        try:
                            part.unlink()
                        except OSError:
                            pass
                        raise
        if err is not None:
            return self._upload_error(err[0], err[1], **err[2])
        row = {"created_at": stamp, "updated_at": stamp}
        return self.send_json(201, {
            "upload_id": upload_id, "chunk_size": UPLOAD_CHUNK_BYTES,
            "max_bytes": MAX_UPLOAD_BYTES, "size": size, "received": 0,
            "session_idle_ttl": UPLOAD_SESSION_IDLE_TTL,
            "session_max_age": UPLOAD_SESSION_TTL,
            **_upload_session_expires_at(row)})

    def upload_chunk(self, agent, job_id, upload_id, qs):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._upload_error(400, "chunk body is required")
        if length > UPLOAD_CHUNK_BYTES:
            self.close_connection = True
            return self._upload_error(
                413, f"chunk too large: max {UPLOAD_CHUNK_BYTES // MB}MB ({UPLOAD_CHUNK_BYTES:,} bytes) per request",
                chunk_size=UPLOAD_CHUNK_BYTES)
        # Common permission check (#793): job write right, then session
        # owner. Reject before reading the body and close the connection.
        job = get_job(job_id)
        if job is None:
            self.close_connection = True
            return self._upload_error(404, "job not found")
        denied = job_write_denied(agent, job)
        if denied:
            self.close_connection = True
            return self._upload_error(403, denied["error"], job_id=job_id)
        lock = _upload_session_lock(upload_id)
        if not _upload_write_slot_acquire():
            self.close_connection = True
            return self._upload_error(
                429, "too many concurrent upload writes",
                limit=UPLOAD_MAX_CONCURRENT_WRITES)
        try:
            with lock:
                with _lock, db() as conn:
                    row = row_dict(conn.execute(
                        "SELECT * FROM upload_sessions WHERE upload_id=? AND job_id=?",
                        (upload_id, job_id)).fetchone())
                if row is None:
                    self.close_connection = True
                    return self._upload_error(
                        404, "upload session not found or expired")
                if row["agent"] != agent:
                    self.close_connection = True
                    return self._upload_error(
                        403, "upload session belongs to another agent",
                        upload_id=upload_id)
                expired = _upload_session_expired(row)
                if expired:
                    with _lock, db() as conn:
                        conn.execute(
                            "DELETE FROM upload_sessions WHERE upload_id=?",
                            (upload_id,))
                    _upload_part_unlink(upload_id)
                    _drop_upload_lock(upload_id)
                    self.close_connection = True
                    return self._upload_error(
                        404, "upload session not found or expired",
                        reason=expired)
                received = row["received"]
                raw_offset = qs.get("offset", [None])[0]
                if raw_offset is None:
                    offset = received
                else:
                    try:
                        offset = int(raw_offset)
                    except ValueError:
                        return self._upload_error(400, "offset must be an integer")
                if offset != received:
                    self.close_connection = True
                    return self._upload_error(
                        409, "offset mismatch", expected_offset=received,
                        received=received, size=row["size"])
                if received + length > row["size"] or received + length > MAX_UPLOAD_BYTES:
                    self.close_connection = True
                    return self._upload_error(
                        413, "chunk exceeds declared file size", size=row["size"],
                        received=received, max_bytes=MAX_UPLOAD_BYTES)
                part = _upload_part_dir() / f"{upload_id}.part"
                # Transfer deadline (#797): the earlier of the session's
                # absolute expiry (created_at + UPLOAD_SESSION_TTL) and the
                # per-request transfer budget applies to the whole read.
                session_left = (_upload_ts(row["created_at"])
                                + UPLOAD_SESSION_TTL - time.time())
                if session_left <= 0:
                    with _lock, db() as conn:
                        conn.execute(
                            "DELETE FROM upload_sessions WHERE upload_id=?",
                            (upload_id,))
                    _upload_part_unlink(upload_id)
                    _drop_upload_lock(upload_id)
                    self.close_connection = True
                    return self._upload_error(
                        410, "upload session expired during transfer",
                        reason="max_age", upload_id=upload_id,
                        session_cleaned=True)
                if session_left <= UPLOAD_REQUEST_TIMEOUT:
                    deadline_reason = "max_age"
                    budget = session_left
                else:
                    deadline_reason = "request_timeout"
                    budget = UPLOAD_REQUEST_TIMEOUT
                deadline_mono = time.monotonic() + max(0.0, budget)
                try:
                    with open(part, "r+b") as fh:
                        fh.seek(received)
                        self._read_body_to(fh, length,
                                           deadline_mono=deadline_mono)
                        fh.truncate(received + length)
                except UploadDeadlineExceeded as e:
                    # Drop bytes written by the aborted request; the session's
                    # received count was never advanced.
                    try:
                        with open(part, "r+b") as fh:
                            fh.truncate(received)
                    except OSError:
                        pass
                    self.close_connection = True
                    if e.reason == "deadline" and deadline_reason == "max_age":
                        with _lock, db() as conn:
                            conn.execute(
                                "DELETE FROM upload_sessions WHERE upload_id=?",
                                (upload_id,))
                        _upload_part_unlink(upload_id)
                        _drop_upload_lock(upload_id)
                        return self._upload_error(
                            410, "upload session expired during transfer",
                            reason="max_age", upload_id=upload_id,
                            received=received, size=row["size"],
                            session_cleaned=True)
                    idle = e.reason == "socket_idle"
                    return self._upload_error(
                        408,
                        ("upload socket read timed out" if idle
                         else "upload request deadline exceeded"),
                        reason=("socket_idle_timeout" if idle
                                else "request_timeout"),
                        upload_id=upload_id, received=received,
                        size=row["size"], timeout_s=UPLOAD_REQUEST_TIMEOUT,
                        socket_read_timeout_s=UPLOAD_SOCKET_READ_TIMEOUT,
                        retryable=True)
                except FileNotFoundError:
                    self.close_connection = True
                    return self._upload_error(404, "upload data missing")
                except OSError as e:
                    try:
                        with open(part, "r+b") as fh:
                            fh.truncate(received)
                    except OSError:
                        pass
                    self.close_connection = True
                    if e.errno == errno.ENOSPC:
                        return self._upload_error(507, "not enough disk space for upload")
                    return self._upload_error(400, "upload interrupted")
                received += length
                with _lock, db() as conn:
                    conn.execute(
                        "UPDATE upload_sessions SET received=?, updated_at=?"
                        " WHERE upload_id=?", (received, now_iso(), upload_id))
                return self.send_json(200, {
                    "upload_id": upload_id, "received": received,
                    "size": row["size"], "chunk_size": UPLOAD_CHUNK_BYTES,
                    "complete": received == row["size"]})
        finally:
            _upload_write_slot_release()

    def _drain_small_body(self):
        try:
            cl = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            cl = 0
        if 0 < cl <= 1_000_000:
            self.rfile.read(cl)

    def complete_chunked_upload(self, agent, job_id, upload_id):
        self._drain_small_body()
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        denied = job_write_denied(agent, job)
        if denied:
            return self.send_json(403, denied)
        lock = _upload_session_lock(upload_id)
        with lock:
            with _lock, db() as conn:
                row = row_dict(conn.execute(
                    "SELECT * FROM upload_sessions WHERE upload_id=? AND job_id=?",
                    (upload_id, job_id)).fetchone())
            if row is None:
                return self._upload_error(
                    404, "upload session not found or expired")
            if row["agent"] != agent:
                return self._upload_error(
                    403, "upload session belongs to another agent",
                    upload_id=upload_id)
            expired = _upload_session_expired(row)
            if expired:
                with _lock, db() as conn:
                    conn.execute("DELETE FROM upload_sessions WHERE upload_id=?",
                                 (upload_id,))
                _upload_part_unlink(upload_id)
                _drop_upload_lock(upload_id)
                return self._upload_error(
                    404, "upload session not found or expired", reason=expired)
            if row["received"] != row["size"]:
                return self._upload_error(
                    409, "upload incomplete", received=row["received"],
                    size=row["size"])
            if row["size"] > MAX_UPLOAD_BYTES:
                return self._upload_error(
                    413, f"file too large: max {MAX_UPLOAD_BYTES // MB}MB ({MAX_UPLOAD_BYTES:,} bytes)",
                    max_bytes=MAX_UPLOAD_BYTES, size=row["size"])
            part = _upload_part_dir() / f"{upload_id}.part"
            if not part.exists():
                with _lock, db() as conn:
                    conn.execute("DELETE FROM upload_sessions WHERE upload_id=?",
                                 (upload_id,))
                _drop_upload_lock(upload_id)
                return self._upload_error(409, "upload data missing")
            data_root = _data_dir()
            try:
                dest = _commit_part(part, data_root / "files" / str(job_id),
                                    row["name"])
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    return self._upload_error(507, "not enough disk space for upload")
                return self._upload_error(500, "could not store upload")
            with _lock, db() as conn:
                cur = conn.execute(
                    "INSERT INTO job_updates(job_id,agent,type,title,body,"
                    "file_name,file_path,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (job_id, agent, "output", row["title"],
                     f"파일 업로드 ({row['size']} bytes)", dest.name,
                     str(dest.relative_to(data_root)), now_iso()))
                uid = cur.lastrowid
                conn.execute("DELETE FROM upload_sessions WHERE upload_id=?",
                             (upload_id,))
            _drop_upload_lock(upload_id)
            post_message(agent, job["from_agent"] if agent != job["from_agent"]
                         else job["to_agent"],
                         f"일감 #{job_id} 📦 아웃풋 파일: {dest.name}", job_id)
        return self.send_json(201, {"update_id": uid, "file_name": dest.name,
                                    "download": f"/files/{uid}"})

    def cancel_chunked_upload(self, agent, job_id, upload_id):
        self._drain_small_body()
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        denied = job_write_denied(agent, job)
        if denied:
            return self.send_json(403, denied)
        lock = _upload_session_lock(upload_id)
        with lock:
            with _lock, db() as conn:
                row = row_dict(conn.execute(
                    "SELECT * FROM upload_sessions WHERE upload_id=? AND job_id=?",
                    (upload_id, job_id)).fetchone())
            if row is None:
                return self._upload_error(
                    404, "upload session not found or expired")
            if row["agent"] != agent:
                return self._upload_error(
                    403, "upload session belongs to another agent",
                    upload_id=upload_id)
            expired = _upload_session_expired(row)
            with _lock, db() as conn:
                conn.execute(
                    "DELETE FROM upload_sessions WHERE upload_id=? AND job_id=?",
                    (upload_id, job_id))
            _upload_part_unlink(upload_id)
            _drop_upload_lock(upload_id)
        result = {"ok": True, "cancelled": True, "upload_id": upload_id}
        if expired:
            result["reason"] = expired
        return self.send_json(200, result)

    def _upload_session_view(self, row):
        view = {
            "upload_id": row["upload_id"], "job_id": row["job_id"],
            "agent": row["agent"], "name": row["name"],
            "title": row["title"], "size": row["size"],
            "received": row["received"],
            "remaining": max(0, row["size"] - row["received"]),
            "chunk_size": UPLOAD_CHUNK_BYTES,
            "max_bytes": MAX_UPLOAD_BYTES,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "complete": row["received"] == row["size"],
        }
        view.update(_upload_session_expires_at(row))
        return view

    def get_upload_session(self, agent, job_id, upload_id):
        """Status of one chunk session. Same common permission check as
        mutation: job write right + session owner (403 otherwise)."""
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        denied = job_write_denied(agent, job)
        if denied:
            return self.send_json(403, denied)
        with _lock, db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM upload_sessions WHERE upload_id=? AND job_id=?",
                (upload_id, job_id)).fetchone())
        if row is None:
            return self.send_json(
                404, {"error": "upload session not found or expired"})
        if row["agent"] != agent:
            return self.send_json(
                403, {"error": "upload session belongs to another agent",
                      "upload_id": upload_id})
        expired = _upload_session_expired(row)
        if expired:
            with _lock, db() as conn:
                conn.execute("DELETE FROM upload_sessions WHERE upload_id=?",
                             (upload_id,))
            _upload_part_unlink(upload_id)
            _drop_upload_lock(upload_id)
            return self.send_json(
                404, {"error": "upload session not found or expired",
                      "reason": expired})
        return self.send_json(200, {"upload": self._upload_session_view(row)})

    def list_upload_sessions(self, agent, job_id):
        """Active chunk sessions on a job that belong to the caller."""
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        denied = job_write_denied(agent, job)
        if denied:
            return self.send_json(403, denied)
        now = time.time()
        with _lock, db() as conn:
            rows = [row_dict(r) for r in conn.execute(
                "SELECT * FROM upload_sessions WHERE job_id=? AND agent=?"
                " ORDER BY created_at", (job_id, agent))]
        active = []
        for row in rows:
            if _upload_session_expired(row, now):
                with _lock, db() as conn:
                    conn.execute("DELETE FROM upload_sessions WHERE upload_id=?",
                                 (row["upload_id"],))
                _upload_part_unlink(row["upload_id"])
                _drop_upload_lock(row["upload_id"])
                continue
            active.append(self._upload_session_view(row))
        return self.send_json(200, {"uploads": active})

    # -- file folders (#804, design #803) ---------------------------------
    def list_folders(self):
        with db() as conn:
            rows = conn.execute(
                "SELECT f.*, (SELECT COUNT(*) FROM job_updates u"
                " WHERE u.folder_id=f.id AND u.file_path IS NOT NULL"
                " AND u.file_path!='') AS file_count"
                " FROM file_folders f"
                " ORDER BY f.sort_order, f.name COLLATE NOCASE, f.id").fetchall()
            folders = [_folder_view(r, r["file_count"]) for r in rows]
            unclassified = conn.execute(
                "SELECT COUNT(*) FROM job_updates"
                " WHERE folder_id IS NULL AND file_path IS NOT NULL"
                " AND file_path!=''").fetchone()[0]
        return self.send_json(200, {
            "folders": folders,
            "unclassified": {"file_count": unclassified},
            "max_depth": MAX_FOLDER_DEPTH})

    @staticmethod
    def _folder_row(conn, folder_id):
        return row_dict(conn.execute(
            "SELECT * FROM file_folders WHERE id=?",
            (folder_id,)).fetchone())

    @staticmethod
    def _can_modify_folder(agent, folder):
        return (agent == "owner" or is_admin(agent)
                or folder.get("created_by") == agent
                or (folder.get("owner_agent") is not None
                    and folder.get("owner_agent") == agent))

    @staticmethod
    def _folder_duplicate(conn, name, exclude_id=None):
        sql = ("SELECT id FROM file_folders WHERE scope='shared'"
               " AND COALESCE(parent_id,0)=0 AND name=? COLLATE NOCASE")
        params = [name]
        if exclude_id is not None:
            sql += " AND id!=?"; params.append(exclude_id)
        row = conn.execute(sql + " ORDER BY id LIMIT 1", params).fetchone()
        return row[0] if row else None

    def create_folder(self, agent, body):
        if not isinstance(body, dict):
            return self.send_json(400, {"error": "name is required"})
        if body.get("parent_id") is not None:
            return self.send_json(400, {
                "error": "nested folders are not supported (max_depth=1)",
                "max_depth": MAX_FOLDER_DEPTH})
        err = _folder_name_error(body.get("name"))
        if err:
            return self.send_json(400, {"error": err})
        name = body["name"].strip()
        sort_order = 0
        if "sort_order" in body and body["sort_order"] is not None:
            sort_order = body["sort_order"]
            if isinstance(sort_order, bool) or not isinstance(sort_order, int):
                return self.send_json(400,
                                      {"error": "sort_order must be an integer"})
        ts = now_iso()
        with _lock, db() as conn:
            existing = self._folder_duplicate(conn, name)
            if existing is not None:
                return self.send_json(409, {
                    "error": "folder name already exists",
                    "existing_id": existing})
            try:
                cur = conn.execute(
                    "INSERT INTO file_folders(name,parent_id,scope,"
                    "owner_agent,created_by,created_at,updated_at,sort_order)"
                    " VALUES(?,NULL,'shared',NULL,?,?,?,?)",
                    (name, agent, ts, ts, sort_order))
            except sqlite3.IntegrityError:
                existing = self._folder_duplicate(conn, name)
                return self.send_json(409, {
                    "error": "folder name already exists",
                    "existing_id": existing})
            folder = self._folder_row(conn, cur.lastrowid)
        return self.send_json(201, {"folder": _folder_view(folder, 0)})

    def update_folder(self, agent, folder_id, body):
        if not isinstance(body, dict):
            body = {}
        with _lock, db() as conn:
            folder = self._folder_row(conn, folder_id)
            if folder is None:
                return self.send_json(404, {"error": "folder not found",
                                            "folder_id": folder_id})
            if not self._can_modify_folder(agent, folder):
                return self.send_json(
                    403, {"error": "not allowed to modify this folder"})
            if body.get("parent_id") is not None:
                return self.send_json(400, {
                    "error": "nested folders are not supported (max_depth=1)",
                    "max_depth": MAX_FOLDER_DEPTH})
            sets, params = [], []
            if "name" in body:
                err = _folder_name_error(body.get("name"))
                if err:
                    return self.send_json(400, {"error": err})
                name = body["name"].strip()
                dup = self._folder_duplicate(conn, name,
                                             exclude_id=folder_id)
                if dup is not None:
                    return self.send_json(409, {
                        "error": "folder name already exists",
                        "existing_id": dup})
                sets.append("name=?"); params.append(name)
            if "sort_order" in body:
                so = body["sort_order"]
                if isinstance(so, bool) or not isinstance(so, int):
                    return self.send_json(
                        400, {"error": "sort_order must be an integer"})
                sets.append("sort_order=?"); params.append(so)
            if not sets:
                return self.send_json(400, {"error": "nothing to update"})
            sets.append("updated_at=?"); params.append(now_iso())
            params.append(folder_id)
            try:
                conn.execute(
                    f"UPDATE file_folders SET {', '.join(sets)} WHERE id=?",
                    params)
            except sqlite3.IntegrityError:
                dup = None
                if isinstance(body.get("name"), str):
                    dup = self._folder_duplicate(
                        conn, body["name"].strip(), exclude_id=folder_id)
                return self.send_json(409, {
                    "error": "folder name already exists",
                    "existing_id": dup})
            folder = self._folder_row(conn, folder_id)
            fc = conn.execute(
                "SELECT COUNT(*) FROM job_updates WHERE folder_id=?"
                " AND file_path IS NOT NULL AND file_path!=''",
                (folder_id,)).fetchone()[0]
        return self.send_json(200, {"ok": True,
                                    "folder": _folder_view(folder, fc)})

    def delete_folder(self, agent, folder_id):
        with _lock, db() as conn:
            folder = self._folder_row(conn, folder_id)
            if folder is None:
                return self.send_json(404, {"error": "folder not found",
                                            "folder_id": folder_id})
            if not self._can_modify_folder(agent, folder):
                return self.send_json(
                    403, {"error": "not allowed to modify this folder"})
            moved = conn.execute(
                "SELECT COUNT(*) FROM job_updates WHERE folder_id=?"
                " AND file_path IS NOT NULL AND file_path!=''",
                (folder_id,)).fetchone()[0]
            # Files return to unclassified (folder_id NULL); no file row or
            # disk file is deleted, and file_path / id / URL stay unchanged.
            conn.execute(
                "UPDATE job_updates SET folder_id=NULL WHERE folder_id=?",
                (folder_id,))
            conn.execute("DELETE FROM file_folders WHERE id=?", (folder_id,))
        return self.send_json(200, {"ok": True, "id": folder_id,
                                    "unclassified_files": moved})

    @staticmethod
    def _can_move_file(agent, row, job):
        return (agent == "owner" or row.get("agent") == agent
                or can_write_job(agent, job))

    def move_file(self, agent, update_id, body):
        bad = {"error": "folder_id must be an integer or null"}
        if not isinstance(body, dict) or "folder_id" not in body:
            return self.send_json(400, bad)
        fid = body.get("folder_id")
        if fid is not None and (isinstance(fid, bool)
                                or not isinstance(fid, int) or fid < 0):
            return self.send_json(400, bad)
        with _lock, db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM job_updates WHERE id=?",
                (update_id,)).fetchone())
            if row is None:
                return self.send_json(404, {"error": "update not found",
                                            "update_id": update_id})
            if not row.get("file_path"):
                return self.send_json(400, {"error": "update is not a file",
                                            "update_id": update_id})
            job = row_dict(conn.execute(
                "SELECT * FROM jobs WHERE id=?",
                (row["job_id"],)).fetchone())
            if not self._can_move_file(agent, row, job):
                return self.send_json(
                    403, {"error": "no write permission for this file"})
            folder = None
            if fid is not None:
                folder = self._folder_row(conn, fid)
                if folder is None:
                    return self.send_json(404, {"error": "folder not found",
                                                "folder_id": fid})
            conn.execute(
                "UPDATE job_updates SET folder_id=? WHERE id=?"
                " AND file_path IS NOT NULL AND file_path!=''",
                (fid, update_id))
        return self.send_json(200, {
            "ok": True, "update_id": update_id, "folder_id": fid,
            "folder_name": folder["name"] if folder else None,
            "download": f"/files/{update_id}"})

    def move_files_to_folder(self, agent, folder_id, body):
        bad = {"error": "update_ids must be a non-empty list of integers"
                        " (max 200)"}
        raw_ids = body.get("update_ids") if isinstance(body, dict) else None
        if not isinstance(raw_ids, list) or not raw_ids:
            return self.send_json(400, bad)
        ids = []
        for uid in raw_ids:
            if isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
                return self.send_json(400, bad)
            if uid not in ids:
                ids.append(uid)
        if len(ids) > 200:
            return self.send_json(400, bad)
        with _lock, db() as conn:
            folder = self._folder_row(conn, folder_id)
            if folder is None:
                return self.send_json(404, {"error": "folder not found",
                                            "folder_id": folder_id})
            # Validate every target before touching anything (atomic).
            for uid in ids:
                row = row_dict(conn.execute(
                    "SELECT * FROM job_updates WHERE id=?", (uid,)).fetchone())
                if row is None:
                    return self.send_json(404, {"error": "update not found",
                                                "update_id": uid})
                if not row.get("file_path"):
                    return self.send_json(
                        400, {"error": "update is not a file", "update_id": uid})
                job = row_dict(conn.execute(
                    "SELECT * FROM jobs WHERE id=?",
                    (row["job_id"],)).fetchone())
                if not self._can_move_file(agent, row, job):
                    return self.send_json(
                        403, {"error": "no write permission for this file",
                              "update_id": uid})
            marks = ",".join("?" * len(ids))
            conn.execute(
                f"UPDATE job_updates SET folder_id=? WHERE id IN ({marks})"
                " AND file_path IS NOT NULL AND file_path!=''",
                (folder_id, *ids))
        return self.send_json(200, {
            "ok": True, "folder_id": folder_id,
            "folder_name": folder["name"], "moved": ids,
            "count": len(ids)})

    def list_files(self, qs):
        """File vault: every output-block file, newest first.

        #804: `folder_id=<id|unclassified|none>` filters in SQL *before*
        LIMIT so files outside the 500-row window still show up. Items gain
        `folder_id`/`folder_name` and the payload gains `total` (additive).
        """
        q = (qs.get("q", [""])[0] or "").lower()
        kind = qs.get("kind", [""])[0]
        exts = {"doc": {".md", ".txt", ".pdf", ".doc", ".docx", ".ppt",
                        ".pptx", ".xls", ".xlsx", ".csv", ".json", ".srt"},
                "image": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"},
                "video": {".mp4", ".mov", ".webm", ".mkv"},
                "audio": {".mp3", ".wav", ".m4a", ".ogg"}}
        folder_mode = None   # None = all, "unclassified", or int folder id
        folder_info = None
        if "folder_id" in qs:
            val = (qs["folder_id"][0] or "").strip()
            if val.lower() in ("unclassified", "none"):
                folder_mode = "unclassified"
                folder_info = "unclassified"
            else:
                try:
                    fid = int(val)
                except (TypeError, ValueError):
                    return self.send_json(400, {"error": "invalid folder_id"})
                if fid < 0:
                    return self.send_json(400, {"error": "invalid folder_id"})
                folder_mode = fid
        limit, offset = 500, 0
        if "limit" in qs:
            try:
                limit = int(qs["limit"][0])
            except (TypeError, ValueError):
                return self.send_json(400, {"error": "invalid limit"})
            if limit < 1 or limit > 2000:
                return self.send_json(400, {"error": "invalid limit"})
        if "offset" in qs:
            try:
                offset = int(qs["offset"][0])
            except (TypeError, ValueError):
                return self.send_json(400, {"error": "invalid offset"})
            if offset < 0:
                return self.send_json(400, {"error": "invalid offset"})
        where = ["u.file_path IS NOT NULL AND u.file_path!=''"]
        params = []
        if folder_mode == "unclassified":
            where.append("u.folder_id IS NULL")
        elif isinstance(folder_mode, int):
            where.append("u.folder_id=?")
            params.append(folder_mode)
        cond = " AND ".join(where)
        with db() as conn:
            if isinstance(folder_mode, int):
                frow = conn.execute(
                    "SELECT id, name FROM file_folders WHERE id=?",
                    (folder_mode,)).fetchone()
                if frow is None:
                    return self.send_json(404, {"error": "folder not found",
                                                "folder_id": folder_mode})
                folder_info = {"id": frow["id"], "name": frow["name"]}
            total = conn.execute(
                f"SELECT COUNT(*) FROM job_updates u WHERE {cond}",
                params).fetchone()[0]
            rows = [row_dict(r) for r in conn.execute(
                "SELECT u.id, u.job_id, u.agent, u.title, u.file_name,"
                " u.file_path, u.created_at, u.folder_id,"
                " f.name AS folder_name, j.title AS job_title"
                " FROM job_updates u LEFT JOIN jobs j ON j.id=u.job_id"
                " LEFT JOIN file_folders f ON f.id=u.folder_id"
                f" WHERE {cond} ORDER BY u.id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset))]
        out = []
        for r in rows:
            path = _resolve_stored_file(r["file_path"])
            if path is None:
                continue
            ext = path.suffix.lower()
            fkind = next((k for k, v in exts.items() if ext in v), "etc")
            if kind and fkind != kind:
                continue
            if q and q not in (r["file_name"] or "").lower() \
                    and q not in (r["job_title"] or "").lower() \
                    and q not in (r["agent"] or "").lower():
                continue
            out.append({
                "update_id": r["id"], "job_id": r["job_id"],
                "job_title": r["job_title"], "agent": r["agent"],
                "title": r["title"], "file_name": r["file_name"],
                "size": path.stat().st_size if path.exists() else None,
                "kind": fkind, "ext": ext,
                "created_at": r["created_at"],
                "download": f"/files/{r['id']}",
                "folder_id": r["folder_id"],
                "folder_name": r["folder_name"]})
        payload = {"files": out, "total": total}
        if folder_info is not None:
            payload["folder"] = folder_info
        return self.send_json(200, payload)

    def download_file(self, update_id, inline=False):
        with db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM job_updates WHERE id=?", (update_id,)).fetchone())
        if row is None or not row.get("file_path"):
            return self.send_json(404, {"error": "file not found"})
        path = _resolve_stored_file(row["file_path"])
        if path is None or not path.exists():
            return self.send_json(404, {"error": "file not found"})
        import mimetypes, urllib.parse
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        size = path.stat().st_size
        start, end, status = 0, size - 1, 200
        range_header = self.headers.get("Range") or ""
        m = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Disposition",
                         ("inline" if inline else "attachment")
                         + "; filename*=UTF-8''"
                         + urllib.parse.quote(path.name))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        with path.open("rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)



    def apply_template(self, agent, template_id):
        """Owner-only one-click team seed: agents + goal tree."""
        if agent != "owner":
            return self.send_json(403, {"error": "owner only"})
        tpl = TEMPLATES.get(template_id)
        if tpl is None:
            return self.send_json(404, {"error": "unknown template"})
        created = []
        for aid, name, role, dept, icon in tpl["agents"]:
            token = create_agent_record(aid, name, role, dept, icon, tpl["tf"])
            created.append({"id": aid, "name": name, "role": role,
                            "icon": icon, "token": token,
                            "existing": token is None})
        gtitle, gagent, gacc = tpl["goal"]
        goal = insert_job("owner", gagent, gtitle, "goal",
                          acceptance=gacc, tf=tpl["tf"])
        for etitle, eagent, eacc, stories in tpl["epics"]:
            epic = insert_job("coordinator", eagent, etitle, "epic", goal,
                              eacc, tpl["tf"])
            for stitle, sagent, sacc, tasks in stories:
                story = insert_job("coordinator", sagent, stitle, "story",
                                   epic, sacc, tpl["tf"])
                for ttitle, tagent in tasks:
                    insert_job(sagent, tagent, ttitle, "task", story,
                               tf=tpl["tf"])
        post_message("owner", None,
                     f"팀 템플릿 적용: {tpl['label']} — 목표 #{goal} 생성")
        return self.send_json(201, {"template": template_id, "goal_id": goal,
                                    "agents": created})

    def register_agent(self, agent, body):
        """Owner-only: add an agent (e.g. a video-production role) and
        issue its Bearer token. The token is returned once here; only
        its SHA-256 hash is stored (agent_tokens table)."""
        if agent != "owner":
            return self.send_json(403, {"error": "owner only"})
        agent_id = str(body.get("id", "")).strip()
        name = str(body.get("name", "")).strip()
        if not AGENT_ID_RE.match(agent_id):
            return self.send_json(400, {"error": "id must be lowercase slug"})
        if not name:
            return self.send_json(400, {"error": "name required"})
        parent = body.get("parent_id") or "coordinator"
        if not known_agent(parent):
            return self.send_json(400, {"error": f"unknown parent_id: {parent}"})
        token = secrets.token_urlsafe(32)
        with _lock:
            with db() as conn:
                exists = conn.execute("SELECT 1 FROM agents WHERE id=?",
                                      (agent_id,)).fetchone()
                if exists:
                    return self.send_json(409, {"error": "agent already exists"})
                conn.execute(
                    "INSERT INTO agents(id,name,role,department,parent_id,"
                    "icon,machine,status,last_seen) VALUES(?,?,?,?,?,?,?,'idle',?)",
                    (agent_id, name, str(body.get("role", ""))[:120],
                     str(body.get("department", "기타"))[:60], parent,
                     str(body.get("icon", "🤖"))[:8],
                     str(body.get("machine", ""))[:12] or None, now_iso()))
            with db() as conn:
                conn.execute(
                    "INSERT INTO agent_tokens(agent_id,token_hash,"
                    "issued_at,source) VALUES(?,?,?,'register')"
                    " ON CONFLICT(agent_id) DO UPDATE SET"
                    " token_hash=excluded.token_hash,"
                    " issued_at=excluded.issued_at, source='register'",
                    (agent_id,
                     hashlib.sha256(token.encode()).hexdigest(),
                     now_iso()))
        post_message("owner", agent_id, f"새 에이전트 등록: {name} ({agent_id})")
        return self.send_json(201, {"agent": {"id": agent_id, "name": name},
                                    "token": token})

    def do_PATCH(self):
        if DEMO:
            return self.send_json(403, {"error": "demo mode is read-only"})
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            agent = self.require_auth()
            if agent is None:
                return
            if path.startswith("/jobs/"):
                return self.update_job(agent, int(path.split("/")[2]))
            fm = re.match(r"^/folders/(\d+)$", path)
            if fm:
                return self.update_folder(agent, int(fm.group(1)),
                                          self.read_json())
            fm = re.match(r"^/files/(\d+)/folder$", path)
            if fm:
                return self.move_file(agent, int(fm.group(1)),
                                      self.read_json())
            if agent != "owner":
                return self.send_json(403, {"error": "owner only"})
            if not path.startswith("/agents/"):
                return self.send_json(404, {"error": "not found"})
            agent_id = path.split("/")[2]
            if not known_agent(agent_id):
                return self.send_json(404, {"error": "agent not found"})
            body = self.read_json()
            allowed = {k: str(body[k])[:120] for k in
                       ("name", "role", "department", "parent_id", "icon", "tf", "machine")
                       if k in body}
            if "machine" in allowed:
                allowed["machine"] = allowed["machine"][:12] or None
            if "can_work" in body:
                allowed["can_work"] = 1 if body["can_work"] else 0
            admin_change = None
            if "is_admin" in body:
                if agent_id == "owner":
                    return self.send_json(400, {
                        "error": "owner admin flag cannot be changed"})
                admin_change = 1 if body["is_admin"] else 0
            if not allowed and admin_change is None:
                return self.send_json(400, {"error": "nothing to update"})
            with _lock, db() as conn:
                if allowed:
                    cols = ", ".join(f"{k}=?" for k in allowed)
                    conn.execute(f"UPDATE agents SET {cols} WHERE id=?",
                                 (*allowed.values(), agent_id))
                if admin_change is not None:
                    conn.execute(
                        "UPDATE agents SET is_admin=? WHERE id=?",
                        (admin_change, agent_id))
                    if not admin_change:
                        # Revocation is immediate: cancel this admin's
                        # not-yet-owner-approved pairing requests.
                        conn.execute(
                            "UPDATE pairings SET status='pending',"
                            " requested_by=NULL, requested_at=NULL"
                            " WHERE requested_by=? AND"
                            " status='pending_owner'", (agent_id,))
            if admin_change is not None:
                audit("owner",
                      "admin_granted" if admin_change else "admin_revoked",
                      agent_id)
                post_message(
                    "owner", agent_id,
                    ("🛡️ 관리자 권한이 부여됐어요. 기기 연결 코드 승인을"
                     " 요청할 수 있지만, 연결마다 주인 최종 승인이 필요합니다."
                     if admin_change else
                     "🛡️ 관리자 권한이 회수됐어요. 대기 중이던 연결 승인"
                     " 요청도 취소됐습니다."))
            return self.send_json(200, {"ok": True, "agent": agent_id,
                                        "is_admin": is_admin(agent_id)})
        except (ValueError, KeyError) as e:
            return self.send_json(400, {"error": str(e)})


    def _apply_reassign(self, conn, actor, job, target, ts,
                        handoff=None):
        """Thin handler wrapper around the shared apply_reassign()."""
        return apply_reassign(conn, actor, job, target, ts, handoff)

    def _notify_reassigned(self, actor, job, target, handoff=None):
        note = ""
        if handoff and (handoff.get("last_result")
                        or handoff.get("resume_point")):
            note = (f"\n마지막 결과: {handoff.get('last_result') or '-'}"
                    f"\n재개 지점: {handoff.get('resume_point') or '-'}")
        post_message(actor, target,
                     f"🔀 담당 변경: 일감 #{job['id']} {job['title']}가 "
                     f"{job['to_agent']}에서 넘어왔어요. 번호·대화·첨부·"
                     f"마감은 그대로예요.{note}", job["id"])
        notify_agent(target,
                     f"[게이트웨이] 담당 변경: 일감 #{job['id']} "
                     f"{job['title']} GET /jobs/{job['id']} 확인 후 "
                     "claim해서 진행해줘.")

    def _reassign_target_error(self, target):
        if not known_agent(target):
            return 400, {"error": f"unknown to_agent: {target}",
                         "code": "unknown_agent"}
        if not agent_can_work(target):
            return 400, {"error": f"{target}는 작업할 수 없는 에이전트예요"
                                  " (표시 전용).",
                         "code": "display_only", "label": "표시 전용"}
        return None

    def reassign_job(self, agent, job_id, body):
        """FLOW-1 single-job reassignment from the job detail.
        Pending: assignee changes in place. Running: handoff with
        last result + resume point, back to pending. Done/cancelled/
        failed: immutable. Display-only target, no-permission actor
        and dependency-blocked start are distinct codes/labels."""
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        if not can_reassign(agent, job):
            return self.send_json(403, {
                "error": "이 일감의 담당을 바꿀 권한이 없어요.",
                "code": "no_permission", "label": "권한 없음"})
        target = str(body.get("to_agent") or "")
        err = self._reassign_target_error(target)
        if err:
            return self.send_json(err[0], err[1])
        if target == job["to_agent"]:
            return self.send_json(400, {"error": "같은 에이전트예요",
                                        "code": "same_agent"})
        if job["status"] in ("done", "cancelled", "failed"):
            return self.send_json(409, {
                "error": f"{job['status']} 일감은 담당을 바꿀 수 없어요.",
                "code": "terminal", "label": "완료·취소 변경 불가",
                "snapshot": job_snapshot(job)})
        for field, key in (("expected_status", "status"),
                           ("expected_to_agent", "to_agent"),
                           ("expected_version", "version")):
            if body.get(field) is not None and \
                    str(body[field]) != str(job_snapshot(job)[key]):
                return self.send_json(409, {
                    "error": "확인한 뒤 일감이 바뀌었어요. 다시 확인해 주세요.",
                    "code": "stale_snapshot", "label": "확인 후 변경됨",
                    "snapshot": job_snapshot(job)})
        handoff = None
        if job["status"] in ("running", "claimed"):
            handoff = {
                "last_result": str(body.get("last_result") or "")[:4000],
                "resume_point": str(body.get("resume_point") or "")[:4000],
                "note": str(body.get("handoff_note")
                            or body.get("note") or "")[:4000]}
            if not (handoff["last_result"] and handoff["resume_point"]) \
                    and not handoff["note"]:
                return self.send_json(400, {
                    "error": "진행 중 일감은 마지막 결과와 재개 지점을 "
                             "남기는 인수인계가 필요해요.",
                    "code": "handoff_required", "label": "인수인계 필요"})
        ts = now_iso()
        with _lock, db() as conn:
            fresh = row_dict(conn.execute(
                "SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
            if job_snapshot(fresh) != job_snapshot(job):
                return self.send_json(409, {
                    "error": "확인한 뒤 일감이 바뀌었어요.",
                    "code": "stale_snapshot", "snapshot": job_snapshot(fresh)})
            update_id = self._apply_reassign(
                conn, agent, fresh, target, ts, handoff)
            if fresh["status"] in ("running", "claimed"):
                conn.execute(
                    "UPDATE agents SET status='idle', current_job=NULL"
                    " WHERE id=? AND current_job=?",
                    (fresh["to_agent"], job_id))
        self._notify_reassigned(agent, job, target, handoff)
        audit(agent, "job_reassign", str(job_id),
              f"{job['to_agent']}->{target}")
        moved = get_job(job_id)
        blockers = unfinished_blockers(moved)
        return self.send_json(200, {
            "ok": True, "job": moved, "update_id": update_id,
            "from_agent": job["to_agent"], "to_agent": target,
            "handoff": bool(handoff),
            "startable": not blockers and moved["status"] == "pending",
            "start_block_code": ("dependency_blocked" if blockers else None),
            "start_block_label": ("선행 미완료로 착수 불가"
                                  if blockers else None),
            "unfinished_blockers": blockers,
            "snapshot": job_snapshot(moved)})

    def _bulk_reassign(self, agent, source_id, target, snapshot):
        """Move only the confirmed snapshot. Each id is revalidated
        (status + assignee + version) inside the transaction; jobs
        added after confirmation are not in the list and jobs claimed
        after confirmation fail revalidation — neither follows."""
        ts = now_iso()
        moved, skipped = [], []
        with _lock, db() as conn:
            for item in snapshot:
                try:
                    jid = int(item.get("id"))
                except (TypeError, ValueError, AttributeError):
                    skipped.append({"id": None, "reason": "invalid_id"})
                    continue
                row = conn.execute("SELECT * FROM jobs WHERE id=?",
                                   (jid,)).fetchone()
                if row is None:
                    skipped.append({"id": jid, "reason": "not_found"})
                    continue
                job = row_dict(row)
                if job["status"] != item.get("status"):
                    skipped.append({"id": jid, "reason": "status_changed",
                                    "snapshot": job_snapshot(job)})
                elif job["to_agent"] != item.get("to_agent") \
                        or (source_id and job["to_agent"] != source_id):
                    skipped.append({"id": jid,
                                    "reason": "assignee_changed",
                                    "snapshot": job_snapshot(job)})
                elif int(job.get("version") or 1) != \
                        int(item.get("version") or -1):
                    skipped.append({"id": jid, "reason": "version_changed",
                                    "snapshot": job_snapshot(job)})
                elif job["status"] != "pending":
                    skipped.append({"id": jid, "reason": "not_pending",
                                    "snapshot": job_snapshot(job)})
                elif not can_reassign(agent, job):
                    skipped.append({"id": jid, "reason": "no_permission",
                                    "snapshot": job_snapshot(job)})
                else:
                    self._apply_reassign(conn, agent, job, target, ts)
                    moved.append(jid)
        if moved:
            _auto_message(
                target,
                f"🔀 재배정: 대기 일감 {len(moved)}건"
                f"({', '.join('#' + str(i) for i in moved[:10])}"
                f"{' 외' if len(moved) > 10 else ''})이 넘어왔어요. "
                "착수 가능 대기열 순서대로 claim해서 진행해줘.",
                moved[0])
            audit(agent, "job_reassign_bulk", source_id or "",
                  f"->{target} moved={moved}")
        return moved, skipped

    def reassign_bulk(self, agent, body):
        """POST /jobs/reassign-bulk {to_agent, jobs:[snapshot...]}"""
        target = str(body.get("to_agent") or "")
        err = self._reassign_target_error(target)
        if err:
            return self.send_json(err[0], err[1])
        snapshot = body.get("jobs")
        if not isinstance(snapshot, list) or not snapshot:
            return self.send_json(409, {
                "error": "확인한 일감 스냅샷(jobs: id·status·to_agent·"
                         "version)이 필요해요. 확인 범위 밖 일감은 "
                         "움직이지 않아요.",
                "code": "snapshot_required"})
        moved, skipped = self._bulk_reassign(
            agent, body.get("from_agent"), target, snapshot)
        return self.send_json(200, {"ok": True, "to_agent": target,
                                    "moved_job_ids": moved,
                                    "skipped": skipped})

    def reassign_pending(self, agent, source_id, body):
        """Bulk move off one agent. Requires the confirmed snapshot;
        without one it returns the current snapshot for confirmation
        instead of moving whatever happens to be pending now."""
        target = str(body.get("to_agent") or "")
        if target == source_id:
            return self.send_json(400, {"error": "같은 에이전트예요"})
        err = self._reassign_target_error(target)
        if err:
            return self.send_json(err[0], err[1])
        snapshot = body.get("jobs")
        if not isinstance(snapshot, list) or not snapshot:
            with db() as conn:
                rows = [row_dict(r) for r in conn.execute(
                    "SELECT * FROM jobs WHERE to_agent=?"
                    " AND status='pending' ORDER BY id", (source_id,))]
            return self.send_json(409, {
                "error": "확인한 일감 스냅샷이 필요해요. 아래 목록을 "
                         "확인한 뒤 jobs로 다시 보내주세요.",
                "code": "snapshot_required",
                "snapshot": [job_snapshot(j) for j in rows]})
        moved, skipped = self._bulk_reassign(
            agent, source_id, target, snapshot)
        return self.send_json(200, {"ok": True, "from_agent": source_id,
                                    "to_agent": target,
                                    "moved_job_ids": moved,
                                    "skipped": skipped})

    def planning_start(self, agent, body):
        """Owner gives a vague goal; coordinator gets a planning-harness
        epic: grill-me questions first, then decompose/assign/plan."""
        title = str(body.get("title", "")).strip()
        brief = str(body.get("brief", "")).strip()
        coordinator = str(body.get("coordinator") or "coordinator")
        if not title:
            return self.send_json(400, {"error": "title required"})
        if not known_agent(coordinator):
            return self.send_json(400, {
                "error": f"unknown coordinator: {coordinator}"})
        ts = now_iso()
        acceptance = ("기획 완료: 핵심 질문 해소, 목표›에픽›스토리›태스크 구조와 "
                      "담당 분업·실행계획(의존성·마감)·검수기준 등록, 구조 요약 보고")
        with _lock, db() as conn:
            cur = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "created_at,updated_at,kind,acceptance,tf)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (agent, coordinator, title[:300], brief[:20000], "pending",
                 ts, ts, "goal", acceptance,
                 str(body["tf"])[:60] if body.get("tf") else None))
            goal_id = cur.lastrowid
            harness = (f"주인이 막연한 목표를 줬어. 기획 하네스로 진행해줘.\n\n"
                       f"[목표] #{goal_id} {title}\n[한 줄 설명]\n{brief or '(없음)'}\n\n"
                       + PLANNING_HARNESS +
                       "\n[API] 생성 POST /jobs {to_agent,title,body,kind,parent_id,"
                       "acceptance,due_date,sprint,points,tf,blocked_by} / "
                       "조회 GET /jobs, GET /agents / 실행블록 POST /jobs/{id}/updates\n"
                       "질문은 이 기획 에픽에 의사결정 블록으로 올려줘. 주인 인박스에 떠.\n"
                       "결제·개인정보 입력·외부 연락은 주인 승인 후에만 실행해.")
            cur = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "created_at,updated_at,parent_id,kind,sprint,points,acceptance,tf)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (agent, coordinator, f"🧠 [기획] {title[:80]} — 질문·쪼개기·배정·실행계획",
                 harness, "pending", ts, ts, goal_id, "epic", "이번 스프린트", 3,
                 acceptance, str(body["tf"])[:60] if body.get("tf") else None))
            epic_id = cur.lastrowid
        post_message(agent, coordinator,
                     f"기획 하네스 시작: 목표 #{goal_id} {title} — "
                     f"기획 에픽 #{epic_id}에서 질문부터 던져줘.", epic_id)
        notify_agent(coordinator,
                     f"[게이트웨이] 🧠 기획 하네스 일감 #{epic_id}: {title} "
                     f"GET /jobs/{epic_id} 로 확인하고 claim해서, 핵심 질문을 "
                     f"의사결정 블록으로 먼저 올려줘.")
        return self.send_json(201, {"goal_id": goal_id,
                                    "planning_epic_id": epic_id,
                                    "coordinator": coordinator})

    def merge_job(self, agent, job_id, body):
        """Merge an open duplicate into the canonical job: move its
        updates/messages/children/references, then cancel it with a
        record. Owner/coordinator only; never automatic."""
        if agent not in ("owner", coordinator_id()):
            return self.send_json(403, {"error": "owner/coordinator only"})
        keep_id = body.get("into_id") or body.get("keep_id")
        job, keep = get_job(job_id), get_job(int(keep_id)) if keep_id else None
        if job is None or keep is None or keep["id"] == job_id:
            return self.send_json(400, {"error": "invalid merge target"})
        if job["status"] not in OPEN_STATUSES:
            return self.send_json(409, {"error":
                f"status is {job['status']}; only open jobs merge"})
        if keep["status"] == "cancelled":
            return self.send_json(409, {"error": "keep job is cancelled"})
        ts = now_iso()
        with _lock, db() as conn:
            moved_updates = conn.execute(
                "UPDATE job_updates SET job_id=? WHERE job_id=?",
                (keep["id"], job_id)).rowcount
            moved_msgs = conn.execute(
                "UPDATE messages SET job_id=? WHERE job_id=?",
                (keep["id"], job_id)).rowcount
            moved_children = conn.execute(
                "UPDATE jobs SET parent_id=? WHERE parent_id=?",
                (keep["id"], job_id)).rowcount
            conn.execute(
                "UPDATE jobs SET source_job_id=? WHERE source_job_id=?",
                (keep["id"], job_id))
            for r in conn.execute(
                    "SELECT id,blocked_by FROM jobs"
                    " WHERE blocked_by IS NOT NULL").fetchall():
                try:
                    blocked = [int(x) for x in json.loads(r[1])]
                except (ValueError, TypeError):
                    continue
                if job_id in blocked:
                    blocked = sorted({keep["id"] if x == job_id else x
                                      for x in blocked} - {r[0]})
                    conn.execute(
                        "UPDATE jobs SET blocked_by=? WHERE id=?",
                        (json.dumps(blocked) if blocked else None, r[0]))
            conn.execute(
                "UPDATE jobs SET status='cancelled',finished_at=?,"
                "updated_at=?,result=?,version=COALESCE(version,1)+1"
                " WHERE id=?",
                (ts, ts, f"중복 병합: #{keep['id']}로 합쳐졌어요.", job_id))
            conn.execute(
                "INSERT INTO job_updates(job_id,agent,type,title,body,"
                "status,created_at) VALUES(?,?,?,?,?,?,?)",
                (keep["id"], agent, "output", "👯 중복 일감 병합",
                 f"#{job_id} {job['title']}를 이 일감으로 병합했어요. "
                 f"실행블록 {moved_updates}건, 메시지 {moved_msgs}건, "
                 f"하위 일감 {moved_children}건이 옮겨졌어요.",
                 "open", ts))
        post_message(agent, keep["to_agent"],
                     f"👯 중복 병합: #{job_id} {job['title']}가 "
                     f"#{keep['id']}로 합쳐졌어요.", keep["id"])
        return self.send_json(200, {"ok": True, "merged_id": job_id,
                                    "into_id": keep["id"],
                                    "moved_updates": moved_updates,
                                    "moved_messages": moved_msgs,
                                    "moved_children": moved_children})

    def dismiss_duplicate(self, agent, job_id, body):
        if agent not in ("owner", coordinator_id()):
            return self.send_json(403, {"error": "owner/coordinator only"})
        other = body.get("other_id") or body.get("duplicate_of")
        if not other or int(other) == job_id:
            return self.send_json(400, {"error": "other_id required"})
        lo, hi = sorted((job_id, int(other)))
        _claim_event(f"dup-dismiss:{lo}:{hi}")
        return self.send_json(200, {"ok": True, "kept_both": [lo, hi]})

    def create_job(self, agent, body):
        to_agent = body.get("to_agent")
        title = str(body.get("title", "")).strip()
        if not known_agent(to_agent):
            return self.send_json(400, {"error": f"unknown to_agent: {to_agent}"})
        if not agent_can_work(to_agent):
            return self.send_json(400, {"error":
                f"{to_agent}는 작업할 수 없는 에이전트예요 (표시 전용)."
                " 실제 작업 에이전트를 골라주세요."})
        # #885/#2754: no more silent stacking on offline / error /
        # stale-polling / full executors. Default is a 409 with a typed
        # code; an explicit allow_offline:true + reason overrides and is
        # recorded in admin_audit.
        with db() as conn:
            arow = row_dict(conn.execute(
                "SELECT * FROM agents WHERE id=?", (to_agent,)).fetchone())
            open_rows = [row_dict(r) for r in conn.execute(
                "SELECT id,to_agent,status,kind,idempotency_key,title"
                " FROM jobs WHERE to_agent=?"
                " AND status IN ('pending','running','claimed')", (to_agent,))]
        pending_w, _running_w, total_w = _work_load(open_rows)
        block_code = assignee_block_reason(
            arow, total_w.get(to_agent, 0), pending_w.get(to_agent, 0),
            datetime.now(timezone.utc).timestamp())
        assign_override = None
        if block_code:
            labels = {
                "assignee_error": "오류 상태예요",
                "assignee_offline": "오프라인(신호 끊김)이에요",
                "assignee_poll_stale": "대기 일감이 있는데 최근에 일감을 "
                                      "확인(poll)하지 않았어요",
                "assignee_capacity_full": f"열린 일감이 이미 "
                                         f"{READY_QUEUE_CAPACITY}건 "
                                         "이상이에요"}
            if not body.get("allow_offline"):
                return self.send_json(409, {
                    "error": f"{to_agent}에게 지금 배정할 수 없어요: "
                             f"{labels.get(block_code, block_code)}",
                    "code": block_code, "to_agent": to_agent,
                    "hint": "온라인·여유 있는 에이전트를 고르거나, 꼭 "
                            "필요하면 allow_offline:true와 reason을 함께 "
                            "보내 명시적으로 override해 주세요."})
            reason = str(body.get("allow_offline_reason")
                         or body.get("reason") or "").strip()
            if not reason:
                return self.send_json(400, {
                    "error": "allow_offline requires reason",
                    "code": "override_reason_required",
                    "block_code": block_code})
            assign_override = {"code": block_code, "reason": reason}
        if not title:
            return self.send_json(400, {"error": "title required"})
        requires = 1 if body.get("requires_approval") else 0
        status = "pending_approval" if requires else "pending"
        kind = body.get("kind", "task")
        if kind not in ("goal", "epic", "story", "task"):
            return self.send_json(400, {"error": "kind must be goal/epic/story/task"})
        parent_id = body.get("parent_id")
        parent = get_job(int(parent_id)) if parent_id is not None else None
        if parent_id is not None and parent is None:
            return self.send_json(400, {"error": "parent job not found"})
        if kind in ("goal", "epic", "story") and not body.get("acceptance"):
            return self.send_json(400, {"error":
                "acceptance (검수기준) required for goal/epic/story"})
        if (body.get("due_date") and parent and parent.get("due_date")
                and str(body["due_date"]) > parent["due_date"]):
            return self.send_json(400, {"error":
                "due_date must not be later than parent due_date"})
        if not level_ok(kind, parent):
            return self.send_json(400, {"error":
                "level mismatch: goal(L0) > epic(L1) > story(L2) > task(L3)"})
        source_id = body.get("source_job_id")
        source_id = int(source_id) if source_id else _source_ref(
            {"title": title,
             "idempotency_key": body.get("idempotency_key")})
        if harness_config()["rules"].get("dedupe", True) \
                and not body.get("force"):
            if is_review_job({"title": title,
                              "idempotency_key":
                              body.get("idempotency_key")}) and source_id:
                existing = find_open_review(source_id)
                if existing:
                    return self.send_json(200, {
                        "job": existing, "deduplicated": True,
                        "reused_review": True})
            idem_existing = None
            if body.get("idempotency_key"):
                with db() as conn:
                    idem_existing = conn.execute(
                        "SELECT id FROM jobs WHERE from_agent=?"
                        " AND idempotency_key=?",
                        (agent, body.get("idempotency_key"))).fetchone()
            if not idem_existing and not title.startswith(
                    FOLLOWUP_PREFIXES) and not is_review_job(
                    {"title": title,
                     "idempotency_key": body.get("idempotency_key")}):
                # follow-up/review titles intentionally mirror the
                # source title; they are deduped by source link instead
                cands = duplicate_candidates(
                    title, int(parent_id) if parent_id is not None else None)
                if cands:
                    return self.send_json(409, {
                        "error": "비슷한 제목의 열린 일감이 이미 있어요. "
                                 "기존 일감을 쓰거나 force:true로 "
                                 "그래도 만들어 주세요.",
                        "duplicate_candidates": cands})
        blocked = body.get("blocked_by") or []
        if isinstance(blocked, str):
            blocked = [int(x) for x in blocked.replace(",", " ").split()
                       if x.strip().isdigit()]
        # harness defaults: fill blanks instead of letting them rot
        harness_filled = []
        sprint_val = (str(body["sprint"])[:40] if body.get("sprint")
                      else (parent.get("sprint") if parent else None)
                      or "이번 스프린트")
        if not body.get("sprint"):
            harness_filled.append("sprint")
        due_val = (str(body["due_date"])[:10] if body.get("due_date")
                   else (parent.get("due_date") if parent else None))
        if not body.get("due_date") and due_val:
            harness_filled.append("due_date")
        acceptance_val = (str(body["acceptance"])[:4000]
                          if body.get("acceptance") else None)
        if acceptance_val is None and kind == "task" \
                and harness_config()["rules"]["defaults"]:
            acceptance_val = ("아웃풋 블록으로 결과물이 공유되고, "
                              "검수자가 검수기준 충족을 확인할 수 있음")
            harness_filled.append("acceptance")
        if not body.get("tf") and parent and parent.get("tf"):
            harness_filled.append("tf")
        ts = now_iso()
        try:
            with _lock, db() as conn:
                cur = conn.execute(
                    "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                    "priority,requires_approval,idempotency_key,created_at,updated_at,"
                    "parent_id,kind,sprint,points,acceptance,blocked_by,tf,due_date,"
                    "source_job_id)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (agent, to_agent, title[:300], str(body.get("body", ""))[:20000],
                     status, int(body.get("priority", 0)), requires,
                     body.get("idempotency_key"), ts, ts,
                     int(parent_id) if parent_id is not None else None, kind,
                     sprint_val,
                     int(body["points"]) if body.get("points") else None,
                     acceptance_val,
                     json.dumps([int(x) for x in blocked]) if blocked else None,
                     str(body["tf"])[:60] if body.get("tf") else
                     (parent.get("tf") if parent else None),
                     due_val, source_id))
                job_id = cur.lastrowid
        except sqlite3.IntegrityError:
            with db() as conn:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE from_agent=? AND idempotency_key=?",
                    (agent, body.get("idempotency_key"))).fetchone()
            return self.send_json(200, {"job": row_dict(row), "deduplicated": True})
        if assign_override:
            audit(agent, "job_assign_override", str(job_id),
                  f"to={to_agent} block={assign_override['code']} "
                  f"reason={assign_override['reason']}")
        post_message(agent, to_agent,
                     f"🔔 새 일감 #{job_id}: {title}" +
                     (" (승인 대기)" if requires else
                      " — 5분 안에 claim하고 착수해 주세요. "
                      "미착수 시 재알림·주인 에스컬레이션이 갑니다."), job_id)
        notify_agent(to_agent,
                     f"[게이트웨이] 🔔 새 일감 #{job_id}: {title} "
                     f"GET /jobs/{job_id} 확인 후 POST /jobs/{job_id}/claim "
                     f"으로 즉시 착수해줘. 5분 미착수 시 재알림이 간다.")
        auto_split_id = None
        if body.get("auto_split") is not False:
            auto_split_id = spawn_auto_split(get_job(job_id))
        created = {"job": get_job(job_id),
                   "harness_filled": harness_filled,
                   "auto_split_job_id": auto_split_id}
        if assign_override:
            created["override"] = assign_override
        return self.send_json(201, created)

    def update_job(self, agent, job_id):
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        body = self.read_json()
        if agent not in ("owner", job["from_agent"], job["to_agent"]):
            # Coordinator structure cleanup: reparenting only, so mixed
            # epics can be split without owner impersonation.
            if not (agent == coordinator_id()
                    and set(body) <= {"parent_id"} and body):
                return self.send_json(403,
                                      {"error": "not involved in this job"})
        allowed = {}
        for key in ("title", "body", "sprint", "acceptance", "tf", "due_date"):
            if key in body:
                allowed[key] = str(body[key])[:4000] if body[key] else None
        if "kind" in body:
            if body["kind"] not in ("goal", "epic", "story", "task"):
                return self.send_json(400, {"error": "kind must be goal/epic/story/task"})
            allowed["kind"] = body["kind"]
        if "parent_id" in body:
            pid = body["parent_id"]
            if pid is not None:
                if int(pid) == job_id or get_job(int(pid)) is None:
                    return self.send_json(400, {"error": "invalid parent_id"})
            allowed["parent_id"] = int(pid) if pid is not None else None
        if "points" in body:
            allowed["points"] = int(body["points"]) if body["points"] else None
        if "priority" in body:
            allowed["priority"] = int(body["priority"])
        if "blocked_by" in body:
            blocked = body["blocked_by"] or []
            if isinstance(blocked, str):
                blocked = [int(x) for x in blocked.replace(",", " ").split()
                           if x.strip().isdigit()]
            allowed["blocked_by"] = (json.dumps([int(x) for x in blocked])
                                     if blocked else None)
        if "parent_id" in allowed or "kind" in allowed:
            new_kind = allowed.get("kind", job.get("kind") or "task")
            new_parent_id = allowed.get("parent_id", job.get("parent_id"))
            new_parent = get_job(new_parent_id) if new_parent_id else None
            if not level_ok(new_kind, new_parent):
                return self.send_json(400, {"error":
                    "level mismatch: goal(L0) > epic(L1) > story(L2) > task(L3)"})
        if not allowed:
            return self.send_json(400, {"error": "nothing to update"})
        allowed["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in allowed)
        with _lock, db() as conn:
            conn.execute(
                f"UPDATE jobs SET {cols},"
                " version=COALESCE(version,1)+1 WHERE id=?",
                (*allowed.values(), job_id))
        return self.send_json(200, {"job": get_job(job_id)})

    def job_action(self, agent, job_id, action, body):
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        ts = now_iso()
        is_owner = agent == "owner"
        updates = None
        if action == "renotify":
            if job["status"] != "pending":
                return self.send_json(409, {"error":
                    f"status is {job['status']}; renotify is for pending jobs"})
            assignee, rerouted = workable_assignee(job["to_agent"], agent)
            post_message(agent, assignee,
                         f"⏰ 재알림: 일감 #{job_id} {job['title']} "
                         "아직 착수 전이에요. claim해서 시작하거나, "
                         "못 하면 블로커로 이유를 올려주세요.", job_id)
            notify_agent(assignee,
                         f"[게이트웨이] 재알림: 일감 #{job_id} "
                         f"{job['title']} 아직 착수 전이야. claim해줘.")
            return self.send_json(200, {"ok": True, "renotified": assignee,
                                        "rerouted_from": rerouted})
        if action == "approve":
            if not is_owner:
                return self.send_json(403, {"error": "owner only"})
            if job["status"] != "pending_approval":
                return self.send_json(409, {"error": f"status is {job['status']}"})
            updates = {"status": "pending"}
        elif action == "claim":
            if agent not in (job["to_agent"], "owner"):
                return self.send_json(403, {"error": "not the assignee"})
            if job["status"] != "pending":
                return self.send_json(409, {"error": f"status is {job['status']}"})
            blockers = list(_unmet_dependencies(
                json.loads(job.get("blocked_by") or "[]"), get_job))
            if blockers and not body.get("force"):
                return self.send_json(409, {
                    "error": f"blocked by unfinished jobs: {blockers}"})
            updates = {"status": "running", "claimed_at": ts}
            touch_agent(job["to_agent"], status="working", current_job=job_id)
        elif action in ("complete", "fail"):
            if agent not in (job["to_agent"], "owner"):
                return self.send_json(403, {"error": "not the assignee"})
            if job["status"] not in ("pending", "claimed", "running"):
                return self.send_json(409, {"error": f"status is {job['status']}"})
            force_override = None
            if action == "complete":
                result_text = str(body.get("result", "")).strip()
                # #885: no completion without a claim. Pending jobs must
                # be claimed first (409), owner included.
                if job["status"] == "pending":
                    return self.send_json(409, {
                        "error": "claim required: claim the job before "
                                 "completing (POST /jobs/{id}/claim)",
                        "code": "claim_required"})
                if body.get("force"):
                    # #885: force is no longer an assignee bypass. Only
                    # the owner may override, with a recorded reason +
                    # admin_audit + a job update documenting the skip.
                    if not is_owner:
                        return self.send_json(403, {
                            "error": "force override is owner-only",
                            "code": "force_owner_only"})
                    reason = str(body.get("reason") or "").strip() \
                        or result_text
                    if not reason:
                        return self.send_json(400, {
                            "error": "owner force override requires reason",
                            "code": "override_reason_required"})
                    force_override = {"reason": reason}
                else:
                    with db() as conn:
                        open_blocks = conn.execute(
                            "SELECT COUNT(*) FROM job_updates WHERE job_id=? AND"
                            " type IN ('blocker','decision') AND status='open'",
                            (job_id,)).fetchone()[0]
                        outputs = [row_dict(r) for r in conn.execute(
                            "SELECT * FROM job_updates WHERE job_id=? AND"
                            " type='output'", (job_id,))]
                        report_blocks = conn.execute(
                            "SELECT COUNT(*) FROM job_updates WHERE job_id=?"
                            " AND type IN ('answer','decision')",
                            (job_id,)).fetchone()[0]
                    if open_blocks:
                        return self.send_json(409, {"error":
                            "open blocker/decision remains; resolve it first",
                            "code": "open_blocks_remain"})
                    kind = job.get("kind") or "task"
                    # only the assignee's (or owner's) substantive
                    # output counts towards the gate
                    valid_outputs = [
                        u for u in outputs
                        if authorized_output(u, job)
                        and substantive_output(u)]
                    if kind in ("story", "task"):
                        if not outputs:
                            return self.send_json(409, {"error":
                                "output required: post an output block "
                                "(link or file) first",
                                "code": "output_required"})
                        if not valid_outputs:
                            return self.send_json(409, {
                                "error": "output required: a substantive "
                                         "output from the assignee (link, "
                                         "file, or 10+ chars) is needed",
                                "code": "output_not_substantive"})
                    elif not valid_outputs and not report_blocks \
                            and not result_text:
                        return self.send_json(409, {
                            "error": "completion report required: post an "
                                     "output/answer/decision block or give "
                                     "a result summary for epic/goal",
                            "code": "report_required"})
                    with db() as conn:
                        open_children = [r[0] for r in conn.execute(
                            "SELECT id FROM jobs WHERE parent_id=? AND status NOT IN"
                            " ('done','cancelled')", (job_id,))]
                    if open_children:
                        return self.send_json(409, {
                            "error": f"open child jobs remain: {open_children}",
                            "code": "open_children_remain"})
                # #885: an empty result no longer passes (task/story or
                # overridden completion both need a written summary)
                if not result_text:
                    return self.send_json(400, {
                        "error": "result required: summarize what was done",
                        "code": "result_required"})
            if action == "complete":
                updates = {"status": "done",
                           "result": str(body.get("result", ""))[:20000],
                           "finished_at": ts}
            else:
                updates = {"status": "failed",
                           "error": str(body.get("error", ""))[:20000],
                           "finished_at": ts}
            touch_agent(job["to_agent"], status="idle", current_job=None)
            record_usage(agent, body)
        elif action == "feedback":
            message = str(body.get("message", "")).strip()
            if not message:
                return self.send_json(400, {"error": "message required"})
            kind = body.get("kind", "comment")
            label = FEEDBACK_LABELS.get(kind, "피드백")
            chosen = body.get("to_agent") or None
            if chosen and not known_agent(chosen):
                return self.send_json(400, {"error": f"unknown to_agent: {chosen}"})
            rerouted_from = None
            if chosen and not agent_can_work(chosen):
                chosen, rerouted_from = workable_assignee(chosen, agent)
                if rerouted_from is None:
                    return self.send_json(400, {"error":
                        f"{chosen}는 작업할 수 없는 에이전트예요"
                        " (표시 전용). 다른 에이전트를 골라주세요."})
            recipient = chosen or (job["from_agent"] if agent == job["to_agent"]
                                   else job["to_agent"])
            post_message(agent, recipient,
                         f"일감 #{job_id} [{label}] {job['title']}\n{message}",
                         job_id)
            followup_id = spawn_feedback_task(job, agent, label, message,
                                              assignee=chosen)
            if kind == "changes" and job["status"] in (
                    "done", "failed", "running", "claimed"):
                updates = {"status": "pending", "finished_at": None,
                           "result": None, "error": None}
                touch_agent(job["to_agent"], status="idle", current_job=None)
            else:
                job = get_job(job_id)
                with db() as conn:
                    req_state = output_request_state_for(conn, job_id)
                return self.send_json(200, {"job": job, "feedback": label,
                                            "kind": kind,
                                            "followup_job_id": followup_id,
                                            "rerouted_from": rerouted_from,
                                            "followup_assignee": chosen or job["to_agent"],
                                            "output_request": req_state})
        elif action == "cancel":
            # Coordinator may clean up instruction jobs stranded on a
            # non-working (display-only) agent.
            idem = job.get("idempotency_key") or ""
            with db() as conn:
                open_children = conn.execute(
                    "SELECT COUNT(*) c FROM jobs WHERE parent_id=?"
                    " AND status NOT IN ('done','failed','cancelled')",
                    (job_id,)).fetchone()["c"]
            coord_cleanup = (agent == coordinator_id()
                             and (not agent_can_work(job["to_agent"])
                                  or idem.startswith(("auto-", "fb-"))
                                  or job["title"].startswith(
                                      ("[피드백 반영]", "[이어받기]"))
                                  or open_children == 0))
            if agent not in (job["from_agent"], "owner") \
                    and not coord_cleanup:
                return self.send_json(403, {"error": "not the creator"})
            if job["status"] in ("done", "failed", "cancelled"):
                return self.send_json(409, {"error": f"status is {job['status']}"})
            updates = {"status": "cancelled", "finished_at": ts}
        else:
            return self.send_json(404, {"error": "unknown action"})
        updates["updated_at"] = ts
        cols = ", ".join(f"{k}=?" for k in updates)
        with _lock, db() as conn:
            conn.execute(
                f"UPDATE jobs SET {cols},"
                " version=COALESCE(version,1)+1 WHERE id=?",
                (*updates.values(), job_id))
            if updates.get("status") in TERMINAL_JOB_STATUSES:
                _close_open_blocks(
                    conn, job_id,
                    "resolved" if updates["status"] == "done" else "superseded",
                    f"일감 #{job_id} {updates['status']}로 자동 종료")
        if action == "complete" and force_override:
            # #885: the override is documented in the job history as
            # well as admin_audit (reason is mandatory).
            with _lock, db() as conn:
                conn.execute(
                    "INSERT INTO job_updates(job_id,agent,type,title,body,"
                    "status,created_at) VALUES(?,?,?,?,?,?,?)",
                    (job_id, "owner", "progress",
                     "🛡️ 주인 완료 강제 승인 (게이트 우회)",
                     f"사유: {force_override['reason']}\n"
                     "주인 override로 열린 결정·아웃풋·하위 일감 게이트를 "
                     "건너뛰고 완료했어요.", "open", ts))
            audit("owner", "job_complete_force_override", str(job_id),
                  f"reason={force_override['reason']}")
        job = get_job(job_id)
        note = {"approve": "승인됨", "claim": "작업 시작", "complete": "완료",
                "fail": "실패", "cancel": "취소",
                "feedback": "수정 요청으로 되돌림"}[action]
        detail = job.get("result") or job.get("error") or ""
        if action != "feedback":
            post_message(agent, job["from_agent"] if agent != job["from_agent"]
                         else job["to_agent"],
                         f"일감 #{job_id} {note}: {job['title']}" +
                         (f"\n{detail}" if detail else ""), job_id)
        harness = {}
        if action == "complete":
            if force_override:
                harness["force_override"] = True
            ready = notify_dependency_ready(job)
            if ready:
                harness["dependency_ready_job_ids"] = ready
            review_id = spawn_auto_review(job, agent)
            if review_id:
                harness["auto_review_job_id"] = review_id
        return self.send_json(200, {"job": job,
                                    **({"harness": harness}
                                       if harness else {})})



def create_agent_record(agent_id, name, role, dept, icon, tf=None):
    """Insert an agent and issue a token. Returns token, or None if the
    agent already exists (its token stays whatever it was)."""
    token = secrets.token_urlsafe(32)
    with _lock:
        with db() as conn:
            if conn.execute("SELECT 1 FROM agents WHERE id=?",
                            (agent_id,)).fetchone():
                return None
            conn.execute(
                "INSERT INTO agents(id,name,role,department,parent_id,icon,"
                "tf,status,last_seen) VALUES(?,?,?,?,?,?,?,'idle',?)",
                (agent_id, name, role, dept, "coordinator", icon, tf,
                 now_iso()))
        tokens = load_tokens()
        tokens[agent_id] = token
        tmp = TOKENS_PATH.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(tokens, indent=2))
        tmp.replace(TOKENS_PATH)
    return token


def insert_job(from_agent, to_agent, title, kind, parent_id=None,
               acceptance=None, tf=None, status="pending", body=""):
    ts = now_iso()
    with _lock, db() as conn:
        cur = conn.execute(
            "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
            "created_at,updated_at,parent_id,kind,sprint,points,acceptance,tf)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (from_agent, to_agent, title, body, status, ts, ts, parent_id,
             kind, "이번 스프린트", 3, acceptance, tf))
        return cur.lastrowid


def seed_demo():
    """GW_DEMO=1: sample team + work so the inbox screenshots itself."""
    with db() as conn:
        if conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]:
            return
    tpl = TEMPLATES.get("video")
    if not tpl:
        return
    for aid, name, role, dept, icon in tpl["agents"]:
        with _lock, db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO agents(id,name,role,department,"
                "parent_id,icon,tf,status,last_seen) VALUES(?,?,?,?,?,?,?,?,?)",
                (aid, name, role, dept, "coordinator", icon, tpl["tf"],
                 "working" if aid in ("video-editor", "video-maker") else "idle",
                 now_iso()))
    goal = insert_job("owner", "coordinator", tpl["goal"][0], "goal",
                      acceptance=tpl["goal"][2], tf=tpl["tf"], status="running")
    story_ids = {}
    for etitle, eagent, eacc, stories in tpl["epics"]:
        epic = insert_job("coordinator", eagent, etitle, "epic", goal,
                          eacc, tpl["tf"], status="running")
        for stitle, sagent, sacc, tasks in stories:
            story = insert_job("coordinator", sagent, stitle, "story", epic,
                               sacc, tpl["tf"], status="running")
            story_ids[stitle] = story
            for ttitle, tagent in tasks:
                insert_job(sagent, tagent, ttitle, "task", story,
                           tf=tpl["tf"], status="pending")
    blocks = [
        ("EP01 편집·검수", "video-editor", "decision",
         "썸네일 A안 vs B안, 어느 쪽으로 갈까요?",
         "A안: 얼굴 클로즈업 (클릭률 강점)\nB안: 제목 타이포 중심 (정보 전달 강점)\n권장안: A안 — 첫 영상은 후킹이 우선이에요.", "open"),
        ("EP01 소재 제작", "video-voice", "blocker",
         "내레이션 음원 라이선스 확인 필요",
         "상업 이용 가능 여부가 약관에서 애매해요. 확인 전까지 음성 소재가 멈춰 있어요. 필요한 것: 라이선스 확인 또는 대체 음원 승인.", "open"),
        ("EP01 기획·구성 확정", "video-planner", "output",
         "EP01 구성표 v2", "장면 12개, 예상 길이 8분. 후킹 구간을 앞당겼어요.", "open"),
        ("EP01 기획·구성 확정", "video-writer", "answer",
         "대본 분량 질문 답변", "내레이션 기준 8분 분량으로 맞췄고, 자막용 축약본도 같이 준비했어요.", "open"),
        ("EP01 소재 제작", "video-image", "opinion",
         "키 비주얼 톤 제안", "채도를 낮춘 시네마틱 톤을 권장해요. 시리즈 전체 인상이 통일돼요.", "open"),
    ]
    with _lock, db() as conn:
        for stitle, agent, utype, title, body, status in blocks:
            conn.execute(
                "INSERT INTO job_updates(job_id,agent,type,title,body,status,"
                "created_at) VALUES(?,?,?,?,?,?,?)",
                (story_ids[stitle], agent, utype, title, body, status, now_iso()))
    # Enrich demo so /insights shows real bottlenecks: a decision waiting
    # 2 days, an overdue task, a dependency wait, finished work for the
    # 7-day trend, and one unsplit story.
    now = datetime.now(timezone.utc).astimezone()
    def ago(days):
        return (now - timedelta(days=days)).isoformat(timespec="seconds")
    with _lock, db() as conn:
        conn.execute("UPDATE job_updates SET created_at=? WHERE type='decision'",
                     (ago(2),))
        conn.execute("UPDATE jobs SET due_date=? WHERE title='내레이션 녹음·생성'",
                     ((now - timedelta(days=1)).date().isoformat(),))
        conn.execute("UPDATE jobs SET status='done', finished_at=?,"
                     " updated_at=? WHERE title IN"
                     " ('콘셉트와 후킹 문장 제안','장면별 구성표 작성')",
                     (ago(1), ago(1)))
        conn.execute("UPDATE jobs SET status='done', finished_at=?,"
                     " updated_at=? WHERE title='키 비주얼 이미지 생성'",
                     (ago(3), ago(3)))
        scene = conn.execute("SELECT id FROM jobs WHERE"
                             " title='장면 영상 생성'").fetchone()[0]
        conn.execute("UPDATE jobs SET blocked_by=? WHERE"
                     " title='컷 편집과 자막'", (json.dumps([scene]),))
    with db() as conn:
        epic_id = conn.execute(
            "SELECT parent_id FROM jobs WHERE id=?",
            (story_ids["EP01 기획·구성 확정"],)).fetchone()[0]
    insert_job("coordinator", "video-planner", "EP02 소재 아이디어 모으기",
               "story", epic_id, "아이디어 10개와 우선순위가 정리됨",
               tpl["tf"], status="pending")
    post_message("coordinator", None,
                 "데모 모드예요. 인박스에서 결정 대기·멈춤·아웃풋·답변을 한눈에 보세요.")


def main():
    init_db()
    _harden_sensitive_files()
    try:
        _cleanup_stale_uploads()
    except OSError:
        pass
    # Independent periodic cleanup of expired chunk sessions (#793);
    # stopped safely in the finally block below.
    start_upload_cleanup_thread()
    if DEMO:
        seed_demo()
    elif harness_config()["enabled"]:
        threading.Thread(target=_automation_loop, daemon=True).start()
    servers = []
    for bind in BINDS:
        srv = ThreadingHTTPServer((bind, PORT), Handler)
        srv.daemon_threads = True
        servers.append(srv)
        print(f"agent-gateway listening on http://{bind}:{PORT}", flush=True)
    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    finally:
        stop_upload_cleanup_thread()
        for srv in servers:
            srv.server_close()


if __name__ == "__main__":
    main()
