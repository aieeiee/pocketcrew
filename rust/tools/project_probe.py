import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime


def opaque(value):
    return hashlib.sha256(value.encode()).hexdigest()[:20]


def stamp(text):
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


def git(root, *args):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
               GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    out = subprocess.run(["git", "-c", "core.fsmonitor=false", "--no-optional-locks", *args],
                         cwd=root, env=env, capture_output=True, check=True, timeout=7).stdout
    if len(out) > 8_000_000:
        raise ValueError("git output too large")
    return out.decode("utf-8", "replace").rstrip("\r\n")


def repository(root):
    head, tree = git(root, "rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    status = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=normal").split("\0")
    current = git(root, "branch", "--show-current")
    entries = git(root, "worktree", "list", "--porcelain", "-z").split("\0")
    branches = {v[7:] for v in entries if v.startswith("branch ")}
    tips = git(root, "for-each-ref", "--no-merged="+head,
               "--format=%(refname)%09%(objectname)%09%(committerdate:unix)", "refs/heads").splitlines()
    pending = []
    for line in tips:
        ref, tip, at = line.split("\t")
        pending.append(dict(id=opaque(ref), tip=tip, at=int(at), checked_out=ref in branches))
    pending.sort(key=lambda row: (row["at"], row["id"]))
    count = len(git(root, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines())
    if git(root, "rev-parse", "HEAD") != head or git(root, "branch", "--show-current") != current:
        raise ValueError("revision changed")
    return dict(head=head, tree=tree, branch=opaque("refs/heads/"+current) if current else None,
                tracked_dirty=any(v and not v.startswith("?? ") for v in status),
                untracked=sum(v.startswith("?? ") for v in status), branches=count,
                unmerged=len(pending), aged_unmerged=sum(r["at"] < time.time()-7*86400 for r in pending),
                backlog=pending[:64], worktrees=sum(v.startswith("worktree ") for v in entries),
                detached=entries.count("detached"), prunable=sum(v.startswith("prunable") for v in entries))


def t3_jobs(path, assignments, project_id=None, summary=None):
    result = []
    with sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True, timeout=1) as db:
        db.execute("pragma query_only=on")
        db.execute("begin")
        if project_id and summary is not None:
            rows = db.execute("""
                SELECT r.status, COUNT(*), MAX(COALESCE(r.completed_at,r.requested_at))
                FROM orchestration_v2_projection_threads t
                LEFT JOIN orchestration_v2_projection_runs r ON r.rowid=(
                    SELECT x.rowid FROM orchestration_v2_projection_runs x
                    WHERE x.thread_id=t.thread_id ORDER BY ordinal DESC LIMIT 1)
                WHERE t.project_id=? AND t.deleted_at IS NULL AND t.archived_at IS NULL
                GROUP BY r.status""", (project_id,)).fetchall()
            counts = {k or "no_run": n for k, n, _ in rows}
            summary["session_history"] = dict(threads=sum(counts.values()), last_states=counts,
                                              latest_at=max((stamp(t) for _, _, t in rows if t), default=0))
        for task, item in assignments.items():
            prefix = item["thread"]
            if not re.fullmatch("[a-fA-F0-9-]{8,36}", prefix):
                raise ValueError("thread prefix")
            query = ("SELECT thread_id FROM orchestration_v2_projection_threads "
                     "WHERE (thread_id LIKE ? OR thread_id LIKE ?) AND deleted_at IS NULL")
            values = [prefix+"%", "mcp:"+prefix+"%"]
            if project_id:
                query += " AND project_id=? AND archived_at IS NULL"
                values.append(project_id)
            rows = db.execute(query+" LIMIT 2", values).fetchall()
            if len(rows) != 1:
                continue
            thread = rows[0][0]
            run = db.execute("SELECT run_id,provider,status,requested_at,completed_at FROM "
                             "orchestration_v2_projection_runs WHERE thread_id=? ORDER BY ordinal DESC LIMIT 1",
                             (thread,)).fetchone()
            if not run:
                continue
            rid, provider, status, started, finished = run
            branch = item.get("branch")
            result.append(dict(id=task, session_run=True, worker=opaque(provider+":"+thread), session=opaque(thread),
                               state=status, at=stamp(finished or started), progress_at=None,
                               branch=opaque("refs/heads/"+branch) if branch else None,
                               receipt=opaque(rid) if finished else None))
    return result


def snapshot(project):
    return dict(project=project, at=int(time.time()), jobs=[], proofs=[], goals=[], decisions=[],
                required=[], gaps=[])


def collect(path):
    config = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    s = snapshot(config["project"])
    root = config["repository"]
    try:
        s["repo"] = repository(root)
    except (OSError, ValueError, subprocess.SubprocessError):
        s["gaps"].append("git_unavailable")
    try:
        p = Path(config["records"])
        if p.stat().st_size > 400000:
            raise ValueError()
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        if data["project"] != s["project"]:
            raise ValueError()
        for key in ("proofs", "decisions", "goals", "jobs", "required", "gate", "board_head",
                    "board_at", "ledger_count", "ledger_at"):
            if key in data:
                s[key] = data[key]
        s["decision_count"] = len(s["decisions"])
        for key in ("decisions","goals"):
            s[key[:-1]+"_revision"] = opaque(json.dumps(s[key], sort_keys=True))
    except (OSError, KeyError, ValueError, TypeError):
        s["gaps"].append("records_unavailable")
    if config.get("t3"):
        try:
            jobs = t3_jobs(config["t3"], config["assignments"], config.get("t3_project"), s)
            s["jobs"].extend(jobs)
            if len(jobs) != len(config["assignments"]):
                s["gaps"].append("partial_session_links")
        except (OSError, ValueError, KeyError, sqlite3.Error):
            s["gaps"].append("sessions_unavailable")
    return s


if __name__ == "__main__":
    print(json.dumps(collect(sys.argv[1])))
