"""Open-format exports: Obsidian vault zip, JSON Canvas, Excalidraw, Mermaid."""
import io
import json
import re
import zipfile


def _export_jobs(goal_id=None, *, db_fn, row_dict_fn=None):
    to_dict = row_dict_fn or (lambda r: dict(r) if r is not None else None)
    with db_fn() as conn:
        jobs = [to_dict(r) for r in conn.execute(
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
            "source": "pocketcrew-gateway", "elements": elements,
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
        index = ["# PocketCrew — 목표 구조", ""]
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
                     "tags: [pocketcrew]",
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
