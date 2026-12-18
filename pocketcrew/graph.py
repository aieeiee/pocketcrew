"""Obsidian-style wiki links, backlinks, and graph payloads."""
import json
import re

_WIKI_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_MENTION_RE = re.compile(r"(?<![\w#])#(\d+)\b")


def _norm_key(text):
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def _link_index(conn):
    jobs = [dict(r) for r in conn.execute(
        "SELECT id,title,kind,status,parent_id,blocked_by,to_agent,from_agent,"
        "body,result,created_at FROM jobs ORDER BY id")]
    updates = [dict(r) for r in conn.execute(
        "SELECT id,job_id,agent,type,title,body,file_name,created_at"
        " FROM job_updates ORDER BY id")]
    messages = [dict(r) for r in conn.execute(
        "SELECT id,from_agent,to_agent,job_id,body,created_at"
        " FROM messages ORDER BY id")]
    agents = [dict(r) for r in conn.execute(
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


def links_payload(*, db_fn):
    with db_fn() as conn:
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


def backlinks_payload(job_id, *, db_fn):
    with db_fn() as conn:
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


def graph_payload(goal_id=None, agent_id=None, *, db_fn):
    with db_fn() as conn:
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
