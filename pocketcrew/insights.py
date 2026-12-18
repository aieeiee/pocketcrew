"""Bottleneck detection, plain-language status summaries, and team stats."""
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from .dedupe import FOLLOWUP_PREFIXES, _source_ref, duplicate_pairs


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


def compute_insights(gw):
    now = datetime.now(timezone.utc).astimezone()
    today = now.date()
    with gw.db() as conn:
        jobs = [gw.row_dict(r) for r in conn.execute("SELECT * FROM jobs")]
        updates = [gw.row_dict(r) for r in conn.execute(
            "SELECT * FROM job_updates ORDER BY id")]
        agents = [gw.row_dict(r) for r in conn.execute("SELECT * FROM agents")]
        messages = [gw.row_dict(r) for r in conn.execute(
            "SELECT * FROM messages ORDER BY id")]
    by_id = {j["id"]: j for j in jobs}
    agent_name = {a["id"]: a["name"] for a in agents}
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
                     not in gw.TERMINAL_JOB_STATUSES]
    open_decisions = [u for u in updates
                      if u["type"] == "decision" and u["status"] == "open"
                      and (by_id.get(u["job_id"]) or {}).get("status")
                      not in gw.TERMINAL_JOB_STATUSES]
    stale_decisions = [u for u in open_decisions
                       if (_age_hours(u["created_at"], now) or 0) >= 24]
    overdue = [j for j in live if j.get("due_date")
               and j["due_date"] < today.isoformat()]
    stalled = [j for j in live if j["status"] in ("claimed", "running")
               and (_age_hours(j["updated_at"], now) or 0) >= 48]
    # Normal waits point to the predecessor. Failed, cancelled or missing
    # predecessors need an actionable card on the downstream job.
    waiting_on = {}
    broken_waits = {}
    dep_blocked = 0
    broken_states = {"failed": "실패", "cancelled": "취소", "missing": "없음"}
    for j in live:
        if j["status"] not in ("pending", "pending_approval"):
            continue
        blockers = gw._unmet_dependencies(gw._blocked_ids(j), by_id.get)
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
               and not gw._is_auto_job(j)
               and not [c for c in children.get(j["id"], [])
                        if c["status"] != "cancelled"
                        and not gw._is_auto_job(c)]]

    bottlenecks = []

    def add(btype, severity, title, detail, suggestion,
            job_id=None, agent=None, count=1, **extra):
        bottlenecks.append({
            "type": btype, "severity": severity, "title": title,
            "detail": detail, "suggestion": suggestion,
            "job_id": job_id, "agent": agent, "count": count, **extra})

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
        age = _age_hours(j["updated_at"], now)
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
    if gw.harness_config()["rules"].get("work_sharing", True):
        cooldown = max(1.0, gw.harness_config().get(
            "work_sharing_cooldown_hours", 6))
        bucket = int(now.timestamp() // (cooldown * 3600))
        for a in sorted(agents, key=lambda x: x["id"]):
            if not gw.working_without_job(a, now, by_id):
                continue
            unshared_agents += 1
            running_n = sum(1 for j in live
                            if j["to_agent"] == a["id"]
                            and j["status"] in ("claimed", "running"))
            pending_n = sum(1 for j in live
                            if j["to_agent"] == a["id"]
                            and j["status"] == "pending")
            repeated = gw._event_at(
                f"work-sharing:{a['id']}:{bucket - 1}") is not None
            add("working_without_job", 4 if repeated else 3,
                f"⚠️ 일감 없이 일하는 중: {a['name']}",
                f"{a['name']}가 일하는 중인데 현재 일감이 없어요. "
                f"진행 중으로 잡힌 일감 {running_n}건, 대기 {pending_n}건"
                "이 있지만 지금 뭘 하는지 공유가 안 돼요."
                + (" 반복 경고예요." if repeated else ""),
                "하던 일을 일감으로 등록하거나 기존 일감을 claim하고, "
                "heartbeat에 current_job을 넣어 공유하게 해주세요. "
                "자동 알림도 보냈어요.",
                agent=a["id"], count=1, running_jobs=running_n,
                pending_jobs=pending_n, repeated=repeated)
    # offline/error agents with pending work: suggest reassignment to
    # an idle agent. Suggestion only — the owner clicks to move jobs.
    offline_agents = 0
    if gw.harness_config()["rules"]["offline_reassign"]:
        cutoff = time.time() - 90
        pending_by = {}
        for j in live:
            if j["status"] == "pending":
                pending_by.setdefault(j["to_agent"], []).append(j)
        candidates = []
        for a in agents:
            if a["id"] == "owner" or not gw.agent_can_work(a["id"]):
                continue
            seen = _parse_ts(a.get("last_seen"))
            if seen and seen.timestamp() > cutoff \
                    and a.get("status") not in ("error", "blocked"):
                candidates.append((
                    0 if a.get("status") == "idle" else 1,
                    load.get(a["id"], 0), a["id"]))
        suggested = sorted(candidates)[0][2] if candidates else None
        for a in agents:
            pend = pending_by.get(a["id"], [])
            if a["id"] == "owner" or not pend:
                continue
            seen = _parse_ts(a.get("last_seen"))
            online = bool(seen and seen.timestamp() > cutoff)
            if online and a.get("status") != "error":
                continue
            offline_agents += 1
            oldest = max((_age_hours(j["created_at"], now) or 0)
                         for j in pend)
            state_label = "오류 상태" if a.get("status") == "error" \
                else "오프라인"
            add("offline_agent",
                4 if len(pend) >= 5 or oldest >= 72 else 3,
                f"📴 {a['name']}가 {state_label}인데 대기 일감이 "
                f"{len(pend)}건 쌓여 있어요",
                f"가장 오래된 건 {_age_text(oldest)} 대기 중이에요. "
                "담당이 돌아오기 전에는 아무도 착수하지 못해요.",
                "대기 중인 에이전트에게 재배정하면 바로 굴러가요. "
                "아래 버튼 한 번이면 돼요 (자동 재배정은 안 해요).",
                agent=a["id"], count=len(pend),
                job_ids=[j["id"] for j in pend],
                suggested_agent=(suggested if suggested != a["id"]
                                 else None),
                agent_status=a.get("status"), online=online)
    # duplicate candidates + orphan follow-ups (dedupe harness)
    dup_count = orphan_count = 0
    if gw.harness_config()["rules"].get("dedupe", True):
        try:
            with gw.db() as conn:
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
            pat = re.compile(r"\[(이어받기|피드백 반영)\] #%d\b" % jid)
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
        "generated_at": gw.now_iso(),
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
            "working_without_job": unshared_agents,
            "duplicate_candidates": dup_count,
            "orphan_followups": orphan_count,
            "done_7d": done_7d,
        },
        "bottlenecks": bottlenecks,
        "goals": goals,
        "agents": agent_load,
        "sprints": sprints,
        "current_sprint": current_sprint,
        "trend_7d": trend,
        "harness": gw.harness_payload(),
    }
