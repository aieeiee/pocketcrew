"""Chat thread digest and message search (#896).

Deterministic, rule-based extraction of three kinds of messages from long chat
threads -- decision (결정), todo (할 일), blocker (막힘) -- and a filtered
message search over every message the caller may read (rooms, 1:1, job
feedback). No external LLM key: the same text always classifies the same way.

Routes (token auth, as everywhere else):
  GET /rooms/{id}/digest?since=&until=   digest of one room (member-only)
  GET /chat/digest?room_id=|job_id=      same digest, addressed without the
                                         /rooms path (job_id finds the job room)
  GET /chat/search?q=&from=&room=&job=&kind=&since=&until=&limit=&offset=
                                         message search with filters

Search scope: owner/admin/coordinator see every message; everyone else sees
the room messages of rooms they belong to, plus 1:1 messages they sent or
received, broadcasts, and messages attached to jobs they take part in.

gateway.py calls handle_get() from its own do_GET; chatrooms.py owns the room
membership rules and init_schema(), reused here so both stay in one place.
"""
from __future__ import annotations

import re
from datetime import date

gw = None                      # the gateway module, set by attach()

KINDS = ("decision", "todo", "blocker")
KIND_LABEL = {"decision": "결정", "todo": "할 일", "blocker": "막힘"}
KIND_ICON = {"decision": "🧭", "todo": "✅", "blocker": "⛔"}
# Tie-break when two kinds score the same: a blocker is the most important to
# surface, then a decision, then a todo.
KIND_PRIORITY = {"blocker": 3, "decision": 2, "todo": 1}

MAX_SCAN = 2000                 # newest N messages of a room the digest reads
SEARCH_SCAN_CAP = 5000          # candidate rows a single search request reads
TEXT_MAX = 2000                 # body characters kept on a search/digest item
SNIPPET_WIDTH = 180

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def attach(module) -> None:
    global gw
    gw = module


# ---------------------------------------------------------------- classifier
# Each rule is (kind, compiled regex, weight, label). "Strong" rules carry
# weight 4 and are unambiguous phrases/markers; core verbs weight 3; weak
# cues weight 1-2. A message is classified only when its best kind scores >= 2.
# Decision "결정" is cleaned of request phrases (결정 대기/필요/요청/해줘) before
# matching so "결정 대기 중" falls to blocker and "결정해 주세요" to todo.

_RULE_DEFS = (
    # --- decision -----------------------------------------------------------
    ("decision", r"\[결정\]", 4, "[결정]"),
    ("decision", r"결정\s*[:：]", 4, "결정:"),
    ("decision", r"결정(?:했|됐|됨|한다|하기로|입니다|이에요|이야|이다|이다\.|내렸|내림|완료|됐어|했어)", 4, "결정"),
    ("decision", r"확정", 4, "확정"),
    ("decision", r"하기로\s*(?:했|한다|결정|정했|합의|결론|함)", 4, "하기로"),
    ("decision", r"(?:으로|로)\s*(?:정했|정함|정한다|확정|결정)", 4, "로 정함"),
    ("decision", r"채택(?:했|한다|됐|됨|하기로|함)", 4, "채택"),
    ("decision", r"승인(?:했|됐|됨|한다|합니다|이에요|되었|되셨|했어|됐어)", 4, "승인"),
    ("decision", r"합의(?:했|됐|됨|한다|완료|했어|됐어)", 4, "합의"),
    ("decision", r"결론(?:은|이|:|\s)", 2, "결론"),
    ("decision", r"선택(?:했|한다|함|됨|하기로)", 3, "선택"),
    ("decision", r"\bdecided\b", 4, "decided"),
    ("decision", r"\bapproved\b", 4, "approved"),
    ("decision", r"\bagreed\b", 4, "agreed"),
    ("decision", r"\bfinali[sz]ed\b", 4, "finalized"),
    ("decision", r"\bdecision\s*[:：]", 4, "decision:"),
    ("decision", r"\bLGTM\b", 3, "LGTM"),
    # --- todo ---------------------------------------------------------------
    ("todo", r"\[(?:할\s*일|to-?do|todo|액션|action)\]", 4, "[할 일]"),
    ("todo", r"(?:^|\n)\s*(?:할\s*일|todo|to-?do|action(?:\s*item)?)\s*[:：]", 4, "todo:"),
    ("todo", r"\bTODO\b", 4, "TODO"),
    ("todo", r"\bto-?do\b", 4, "to-do"),
    ("todo", r"\baction\s*item\b", 4, "action item"),
    ("todo", r"해야\s*(?:해|해요|한다|함|합니다|겠|지|만|될|되는데|할|돼|돼요|합니다|한|하는)", 3, "해야"),
    ("todo", r"해야겠", 3, "해야겠"),
    ("todo", r"해\s*(?:줘|줘요|주세요|주십시오|볼게요|보자|봐요|봅시다)", 3, "해줘"),
    ("todo", r"부탁(?:해요|해|드려요|드립니다|함|할게|합니다)", 3, "부탁"),
    ("todo", r"\bplease\b", 3, "please"),
    ("todo", r"\bwill\s+do\b", 3, "will do"),
    ("todo", r"\blet'?s\b", 2, "let's"),
    ("todo", r"다음\s*(?:단계|할\s*일|작업)", 3, "다음 단계"),
    ("todo", r"\bnext\s+step\b", 3, "next step"),
    ("todo", r"\bfollow[- ]?up\b", 3, "follow-up"),
    ("todo", r"(?:담당|맡아|맡기|맡겨|배정)(?:해|줘|할|하면|하기|합시다|하자)?", 2, "담당"),
    ("todo", r"(?:진행|확인|검토|처리|작업|공유|수정|작성|업로드|배포|푸시|머지|테스트|점검|정리|추가|제출)\s*(?:해|해줘|해\s*주|할\s*것|할\s*일|필요|예정|부탁|하자|하기|시작|해요|합니다)", 3, "할 일 동사"),
    ("todo", r"(?:하자|해보자|가보자|치자)\b", 2, "하자"),
    ("todo", r"(?:필요해요?|필요합니다|필요함|필요하다|필요가)", 2, "필요"),
    ("todo", r"(?:예정입니다|예정이에요|예정임|예정이다)", 1, "예정"),
    # --- blocker ------------------------------------------------------------
    ("blocker", r"\[(?:막힘|블로커|blocker|blocked)\]", 4, "[막힘]"),
    ("blocker", r"(?:^|\n)\s*(?:막힘|블로커|blocker|blocked)\s*[:：]", 4, "막힘:"),
    ("blocker", r"⛔", 4, "⛔"),
    ("blocker", r"막힘|막혀|막혔|막히|블로커", 4, "막힘"),
    ("blocker", r"\bblocker\b|\bblocked\b|\bblocking\b", 4, "blocked"),
    ("blocker", r"못\s*(?:함|했|해|한다|합니다|할|하는|됨)", 4, "못 함"),
    ("blocker", r"불가능|불가(?:합니다|해요|함|입니다|\.|$|\s)", 4, "불가"),
    ("blocker", r"실패(?:했|함|됨|합니다|해요|했어|\.|$|\s)", 4, "실패"),
    ("blocker", r"오류|에러|\berror\b|\bexception\b|타임아웃|\btimeout\b", 4, "오류"),
    ("blocker", r"권한(?:이|은)?\s*없|접근\s*불가|접근할\s*수\s*없|접근\s*못", 4, "권한 없음"),
    ("blocker", r"안\s*(?:됨|돼요?|돼|됩니다|되요)", 4, "안 됨"),
    ("blocker", r"응답\s*없|무응답|답이\s*없", 4, "응답 없음"),
    ("blocker", r"대기\s*(?:중|중입니다|하고|상태)|대기중", 4, "대기 중"),
    ("blocker", r"\bwaiting\b|\bpending\b", 3, "waiting"),
    ("blocker", r"(?:차단|중단)(?:됐|됨|되었|되었습니다|했|합니다)", 4, "차단"),
    ("blocker", r"\bHOLD\b", 4, "HOLD"),
    ("blocker", r"보류(?:됐|됨|중|합니다|입니다|\.|$|\s)", 3, "보류"),
    ("blocker", r"(?:\bHTTP\s*[45]\d\d\b|\b[45]\d\d\s*(?:에러|오류|error|응답|코드|status)\b"
               r"|\b(?:에러|오류|error|응답|코드|status)\s*[45]\d\d\b)", 3, "HTTP 오류 코드"),
    ("blocker", r"지연|지체|멈췄|멈춤|멈춰", 2, "지연"),
    ("blocker", r"이슈(?:가)?\s*(?:있|발생)", 1, "이슈"),
)

_RULES = tuple(
    (kind, re.compile(rx, re.IGNORECASE), weight, label)
    for kind, rx, weight, label in _RULE_DEFS)

# Decision "결정/확정" spelled as a request/wait/absence, not a settled decision.
_DECISION_WAIT = re.compile(
    r"(?:결정|확정)(?:이|을|은)?\s*(?:대기|필요|요청|해\s*주|해줘|부탁|기다|받아야|받고|받을"
    r"|해야|할\s*것|하실|해\s*야|없음|없어|없는|없다|전\b)")

# "막힘 없음", "에러 해결", "블로커 클리어" say the opposite of a blocker.
_BLOCKER_CLEAR = re.compile(
    r"(?:막힘|블로커|오류|에러|error|exception|타임아웃|timeout|실패|지연|이슈"
    r"|blocker|blocked)\s*(?:이|가|은|는|을|를|도)?\s*"
    r"(?:없음|없어요|없습니다|없다|없고|없는|없네|해소|해결|0건)"
    r"|(?:블로커|이슈|막힘)\s*(?:를|가|이|는|은)?\s*(?:해결|해소|클리어|clear)",
    re.IGNORECASE)

_MARKER_STRIP = re.compile(
    r"\[(?:결정|할\s*일|todo|to-?do|막힘|블로커|blocker)\]"
    r"|^(?:결정|할\s*일|todo|to-?do|막힘|블로커|blocker)\s*[:：]\s*",
    re.IGNORECASE)
_NORM_STRIP = re.compile(r"[^0-9a-z가-힣]+")
_SPACE = re.compile(r"\s+")


def _decision_text(text):
    return _DECISION_WAIT.sub(" ", text or "")


def _blocker_text(text):
    return _BLOCKER_CLEAR.sub(" ", text or "")


def classify(body, promoted_type=None):
    """Deterministic kind for one message body.

    Returns {"kind": decision|todo|blocker|None, "score": int,
             "matched": [labels], "rule": "promoted"|"keyword"|None}
    promoted_type is the job_updates.type the message was promoted to, when
    it has been (decision/blocker promotions take precedence).
    """
    if promoted_type in ("decision", "blocker"):
        return {"kind": promoted_type, "score": 9,
                "matched": [f"승격:{KIND_LABEL[promoted_type]}"],
                "rule": "promoted"}
    text = (body or "").strip()
    if not text:
        return {"kind": None, "score": 0, "matched": [], "rule": None}
    scores = {k: 0 for k in KINDS}
    matched = {k: [] for k in KINDS}
    for kind, rx, weight, label in _RULES:
        if kind == "decision":
            probe = _decision_text(text)
        elif kind == "blocker":
            probe = _blocker_text(text)
        else:
            probe = text
        if rx.search(probe):
            scores[kind] += weight
            if label not in matched[kind]:
                matched[kind].append(label)
    best = max(KINDS, key=lambda k: (scores[k], KIND_PRIORITY[k]))
    if scores[best] < 2:
        return {"kind": None, "score": 0, "matched": [], "rule": None}
    return {"kind": best, "score": min(scores[best], 9),
            "matched": matched[best], "rule": "keyword"}


def normalize(body):
    """Comparison key for duplicate detection: case, spacing, punctuation and
    a leading category marker are ignored."""
    text = _MARKER_STRIP.sub(" ", (body or "").strip().lower())
    return _NORM_STRIP.sub("", text)


def _clip(text, limit):
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "…"


def _snippet(body, width=SNIPPET_WIDTH):
    flat = _SPACE.sub(" ", body or "").strip()
    return _clip(flat, width)


# ---------------------------------------------------------------- digest
def build_digest(rows, names=None, total_messages=None, truncated=False):
    """Digest for messages in chronological order.

    rows: dicts with id, from_agent, body, created_at, promoted_to, reply_to,
          promoted_type (optional).
    Duplicate messages (same kind, same normalized text) collapse into the
    earliest item, which keeps the duplicate ids in `duplicates` and the total
    count in `duplicate_count`. Each section is chronological.
    """
    names = names or {}
    sections = {k: [] for k in KINDS}
    seen = {}
    scanned = len(rows)
    for r in rows:
        body = r.get("body") or ""
        c = classify(body, r.get("promoted_type"))
        kind = c["kind"]
        if not kind:
            continue
        key = (kind, normalize(body) or f"id:{r.get('id')}")
        dup = seen.get(key)
        if dup is not None:
            dup["duplicates"].append(r.get("id"))
            dup["duplicate_count"] += 1
            continue
        item = {
            "kind": kind,
            "kind_label": KIND_LABEL[kind],
            "kind_icon": KIND_ICON[kind],
            "message_id": r.get("id"),
            "created_at": r.get("created_at"),
            "from_agent": r.get("from_agent"),
            "author_name": names.get(r.get("from_agent"),
                                     r.get("from_agent")),
            "text": _clip(body, TEXT_MAX),
            "snippet": _snippet(body),
            "matched": c["matched"],
            "score": c["score"],
            "rule": c["rule"],
            "promoted_to": r.get("promoted_to"),
            "reply_to": r.get("reply_to"),
            "duplicates": [],
            "duplicate_count": 1,
        }
        seen[key] = item
        sections[kind].append(item)
    counts = {k: len(sections[k]) for k in KINDS}
    counts["total"] = sum(counts.values())
    counts["scanned"] = scanned
    flat = []
    for k in KINDS:
        flat.extend(sections[k])
    flat.sort(key=lambda it: (it.get("created_at") or "",
                              it.get("message_id") or 0))
    return {
        "counts": counts,
        "sections": [{
            "kind": k, "label": KIND_LABEL[k], "icon": KIND_ICON[k],
            "count": len(sections[k]), "items": sections[k],
        } for k in KINDS],
        "items": flat,
        "scanned": scanned,
        "total_messages": total_messages if total_messages is not None
        else scanned,
        "truncated": bool(truncated),
    }


def _readable_room_ids(conn, agent):
    rooms = [gw.row_dict(r) for r in conn.execute("SELECT * FROM chat_rooms")]
    return [r["id"] for r in rooms if gw.chatrooms.is_member(conn, r, agent)]


def _is_privileged(agent):
    return (agent == "owner" or gw.is_admin(agent)
            or agent == gw.coordinator_id())


def _valid_date(value):
    if not value:
        return True
    if not _DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _ranged(messages_sql, params, qs):
    """Add optional since/until (YYYY-MM-DD, on the date part of created_at)."""
    since = (qs.get("since", [""])[0] or "").strip()
    until = (qs.get("until", [""])[0] or "").strip()
    for label, value in (("since", since), ("until", until)):
        if not _valid_date(value):
            raise ValueError(f"invalid {label} (YYYY-MM-DD)")
    if since:
        messages_sql += " AND substr(m.created_at,1,10) >= ?"
        params.append(since)
    if until:
        messages_sql += " AND substr(m.created_at,1,10) <= ?"
        params.append(until)
    return messages_sql, params, {"since": since or None, "until": until or None}


def digest_for_room(conn, room, agent, qs):
    """Build the digest response for one room (membership already checked)."""
    sql = ("SELECT m.id, m.from_agent, m.body, m.created_at, m.promoted_to,"
           " m.reply_to, u.type AS promoted_type"
           " FROM messages m LEFT JOIN job_updates u ON u.id = m.promoted_to"
           " WHERE m.room_id = ?")
    params = [room["id"]]
    try:
        sql, params, window = _ranged(sql, params, qs)
    except ValueError as e:
        return 400, {"error": str(e)}
    total = conn.execute(
        "SELECT COUNT(*) FROM messages m WHERE m.room_id = ?"
        + (" AND substr(m.created_at,1,10) >= ?"
           if window["since"] else "")
        + (" AND substr(m.created_at,1,10) <= ?"
           if window["until"] else ""),
        ([room["id"]] + ([window["since"]] if window["since"] else [])
         + ([window["until"]] if window["until"] else []))).fetchone()[0]
    rows = [gw.row_dict(r) for r in conn.execute(
        sql + " ORDER BY m.id DESC LIMIT ?", (*params, MAX_SCAN))]
    rows.reverse()                         # chronological for the extractor
    names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM agents")}
    digest = build_digest(rows, names, total_messages=total,
                          truncated=total > len(rows))
    view = dict(room)
    digest.update({
        "room": {"id": view.get("id"), "kind": view.get("kind"),
                 "tf": view.get("tf"), "job_id": view.get("job_id"),
                 "title": view.get("title")},
        "generated_at": gw.now_iso(),
        "window": window,
        "max_scan": MAX_SCAN,
        "empty": digest["counts"]["total"] == 0,
    })
    return 200, digest


def _digest_handler(agent, room_id, qs):
    gw.chatrooms.init_schema()
    with gw.db() as conn:
        room = gw.row_dict(conn.execute(
            "SELECT * FROM chat_rooms WHERE id=?", (room_id,)).fetchone())
        if room is None:
            return 404, {"error": "room not found"}
        if not gw.chatrooms.is_member(conn, room, agent):
            return 403, {"error": "방 멤버만 다이제스트를 볼 수 있어요",
                         "room": {"id": room["id"], "kind": room["kind"],
                                  "job_id": room["job_id"]}}
        return digest_for_room(conn, room, agent, qs)


# ---------------------------------------------------------------- search
def _parse_search_qs(qs):
    def one(key, default=""):
        return (qs.get(key, [default])[0] or "").strip()

    q = one("q")
    sender = one("from")
    if sender and not gw.AGENT_ID_RE.match(sender):
        raise ValueError("invalid from")
    kind = one("kind", "all").lower() or "all"
    if kind not in ("all",) + KINDS:
        raise ValueError("kind must be all, decision, todo, or blocker")
    room_raw = one("room")
    job_raw = one("job")
    try:
        room_id = int(room_raw) if room_raw else None
    except ValueError:
        raise ValueError("invalid room")
    try:
        job_id = int(job_raw) if job_raw else None
    except ValueError:
        raise ValueError("invalid job")
    try:
        limit = int(one("limit", "30"))
    except ValueError:
        raise ValueError("invalid limit")
    try:
        offset = int(one("offset", "0"))
    except ValueError:
        raise ValueError("invalid offset")
    if limit < 1 or limit > 100:
        raise ValueError("invalid limit")
    if offset < 0:
        raise ValueError("invalid offset")
    since = one("since")
    until = one("until")
    for label, value in (("since", since), ("until", until)):
        if not _valid_date(value):
            raise ValueError(f"invalid {label} (YYYY-MM-DD)")
    return {"q": q, "from": sender, "kind": kind, "room": room_id,
            "job": job_id, "limit": limit, "offset": offset,
            "since": since, "until": until}


def search_messages(agent, qs):
    """Filtered message search (newest first) across everything readable."""
    try:
        f = _parse_search_qs(qs)
    except ValueError as e:
        return 400, {"error": str(e)}
    gw.chatrooms.init_schema()
    terms = gw._search_terms(f["q"])
    privileged = _is_privileged(agent)
    with gw.db() as conn:
        if f["room"] is not None:
            room = gw.row_dict(conn.execute(
                "SELECT * FROM chat_rooms WHERE id=?", (f["room"],)).fetchone())
            if room is None:
                return 404, {"error": "room not found"}
            if not privileged and not gw.chatrooms.is_member(conn, room, agent):
                return 403, {"error": "방 멤버만 이 방을 검색할 수 있어요",
                             "room": {"id": room["id"], "kind": room["kind"],
                                      "job_id": room["job_id"]}}
        if f["job"] is not None:
            if conn.execute("SELECT 1 FROM jobs WHERE id=?",
                            (f["job"],)).fetchone() is None:
                return 404, {"error": "job not found"}

        clauses, params = [], []
        if privileged:
            clauses.append("1=1")
        else:
            room_ids = _readable_room_ids(conn, agent)
            vis = ["(m.room_id IS NULL AND (m.from_agent=? OR m.to_agent=?"
                   " OR m.to_agent IS NULL OR EXISTS (SELECT 1 FROM jobs j2"
                   " WHERE j2.id=m.job_id AND (j2.from_agent=? OR j2.to_agent=?))))"]
            params.extend([agent, agent, agent, agent])
            if room_ids:
                marks = ",".join("?" * len(room_ids))
                vis.append(f"m.room_id IN ({marks})")
                params.extend(room_ids)
            clauses.append("(" + " OR ".join(vis) + ")")
        if f["from"]:
            clauses.append("m.from_agent = ?")
            params.append(f["from"])
        if f["room"] is not None:
            clauses.append("m.room_id = ?")
            params.append(f["room"])
        if f["job"] is not None:
            clauses.append("m.job_id = ?")
            params.append(f["job"])
        if f["since"]:
            clauses.append("substr(m.created_at,1,10) >= ?")
            params.append(f["since"])
        if f["until"]:
            clauses.append("substr(m.created_at,1,10) <= ?")
            params.append(f["until"])
        if terms:
            expr = ("m.body || ' ' || m.from_agent || ' '"
                    " || COALESCE(m.to_agent,'') || ' #'"
                    " || COALESCE(m.job_id,'') || ' '"
                    " || COALESCE(r.title,'') || ' '"
                    " || COALESCE(j.title,'')")
            match, mp = gw._match_clause(expr, terms)
            clauses.append(match)
            params.extend(mp)
        sql = ("SELECT m.id, m.from_agent, m.to_agent, m.job_id, m.room_id,"
               " m.body, m.created_at, m.promoted_to, m.reply_to,"
               " r.kind AS room_kind, r.title AS room_title,"
               " r.job_id AS room_job_id, j.title AS job_title,"
               " u.type AS promoted_type"
               " FROM messages m"
               " LEFT JOIN chat_rooms r ON r.id = m.room_id"
               " LEFT JOIN jobs j ON j.id = m.job_id"
               " LEFT JOIN job_updates u ON u.id = m.promoted_to"
               " WHERE " + " AND ".join(clauses) +
               " ORDER BY m.id DESC LIMIT ?")
        rows = [gw.row_dict(r) for r in conn.execute(
            sql, (*params, SEARCH_SCAN_CAP + 1))]
        truncated_scan = len(rows) > SEARCH_SCAN_CAP
        if truncated_scan:
            rows = rows[:SEARCH_SCAN_CAP]
        names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM agents")}

    counts = {"all": 0, "decision": 0, "todo": 0, "blocker": 0}
    matched = []
    for r in rows:
        c = classify(r.get("body") or "", r.get("promoted_type"))
        r["_kind"] = c["kind"] or ""
        counts["all"] += 1
        if c["kind"]:
            counts[c["kind"]] += 1
        matched.append((r, c))
    if f["kind"] != "all":
        matched = [(r, c) for r, c in matched if c["kind"] == f["kind"]]
    total = len(matched)
    page = matched[f["offset"]: f["offset"] + f["limit"]]
    results = []
    for r, c in page:
        body = r.get("body") or ""
        item = {
            "type": "message",
            "id": r["id"],
            "room_id": r.get("room_id"),
            "room_kind": r.get("room_kind"),
            "room_title": r.get("room_title"),
            "job_id": r.get("job_id") if r.get("job_id") is not None
            else r.get("room_job_id"),
            "job_title": r.get("job_title"),
            "from_agent": r.get("from_agent"),
            "author_name": names.get(r.get("from_agent"), r.get("from_agent")),
            "to_agent": r.get("to_agent"),
            "created_at": r.get("created_at"),
            "body": _clip(body, TEXT_MAX),
            "snippet": (gw._search_snippet(body, terms, SNIPPET_WIDTH)
                        if terms else _snippet(body)),
            "kind": c["kind"],
            "kind_label": KIND_LABEL.get(c["kind"], ""),
            "matched": c["matched"],
            "promoted_to": r.get("promoted_to"),
            "reply_to": r.get("reply_to"),
        }
        results.append(item)
    has_more = f["offset"] + f["limit"] < total
    return 200, {
        "query": f["q"],
        "terms": terms,
        "filters": {"from": f["from"] or None, "room": f["room"],
                    "job": f["job"], "kind": f["kind"],
                    "since": f["since"] or None, "until": f["until"] or None},
        "scope": "all" if privileged else "participant",
        "counts": counts,
        "total": total,
        "count": len(results),
        "limit": f["limit"],
        "offset": f["offset"],
        "has_more": has_more,
        "next_offset": f["offset"] + f["limit"] if has_more else None,
        "truncated_scan": truncated_scan,
        "results": results,
    }


# ---------------------------------------------------------------- routing
_ROOM_DIGEST = re.compile(r"^/rooms/(\d+)/digest$")


def owns(method, path) -> bool:
    return method == "GET" and (
        path in ("/chat/search", "/chat/digest") or bool(_ROOM_DIGEST.match(path)))


def handle_get(self, agent, path, qs) -> bool:
    try:
        m = _ROOM_DIGEST.match(path)
        if m:
            code, obj = _digest_handler(agent, int(m.group(1)), qs)
        elif path == "/chat/digest":
            room_raw = (qs.get("room_id", [""])[0] or "").strip()
            job_raw = (qs.get("job_id", [""])[0] or "").strip()
            if room_raw:
                try:
                    room_id = int(room_raw)
                except ValueError:
                    return self.send_json(400, {"error": "invalid room_id"}) or True
                code, obj = _digest_handler(agent, room_id, qs)
            elif job_raw:
                try:
                    job_id = int(job_raw)
                except ValueError:
                    return self.send_json(400, {"error": "invalid job_id"}) or True
                gw.chatrooms.init_schema()
                with gw.db() as conn:
                    row = conn.execute(
                        "SELECT id FROM chat_rooms WHERE key=?",
                        (f"job:{job_id}",)).fetchone()
                if row is None:
                    code, obj = 404, {"error": "room not found"}
                else:
                    code, obj = _digest_handler(agent, row[0], qs)
            else:
                code, obj = 400, {"error": "room_id or job_id required"}
        elif path == "/chat/search":
            code, obj = search_messages(agent, qs)
        else:
            code, obj = 404, {"error": "not found"}
    except (ValueError, KeyError) as e:
        code, obj = 400, {"error": str(e)}
    self.send_json(code, obj)
    return True
